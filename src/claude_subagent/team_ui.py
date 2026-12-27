"""Zero-dependency local Web Collaboration Kanban Board for claude-subagent teams."""
from __future__ import annotations

import contextlib
import json
import os
import re
import secrets
import socket
import sys
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from .file_storage import normalize_workspace
from .sessions import list_all_sessions
from .team_audit import audit_team_contracts
from .team_merge import collect_team_diffs, merge_team_members
from .team_store import (
    _load_team,
    _teams_root_dir,
    get_team_dir,
    post_board_message,
    read_board_messages,
    reconcile_team_state,
    validate_team_identifier,
)
from .team_ui_html import render_dashboard_html
from .team_watch import _extract_latest_activity
from .team_worker import _stop_member

_ALLOWED_STRATEGIES = {"merge", "squash", "ff-only"}

_WS_HASH_RE = re.compile(r"^[0-9a-f]{16}$")

def _read_log_tail(log_path: str | None, tail_lines: int) -> str:
    if not log_path or not os.path.isfile(log_path):
        return ""
    limit = max(0, min(int(tail_lines), 2000))
    if limit == 0:
        return ""
    try:
        with open(log_path, "rb") as stream:
            stream.seek(0, os.SEEK_END)
            size = stream.tell()
            if size <= 0:
                return ""
            read_size = min(size, 65536)
            stream.seek(-read_size, os.SEEK_END)
            data = stream.read(read_size)
    except OSError:
        return ""
    lines = data.decode("utf-8", errors="replace").splitlines()
    return "\n".join(lines[-limit:])

def _is_within_root(root_real: str, path: str) -> bool:
    try:
        return os.path.commonpath([root_real, os.path.realpath(path)]) == root_real
    except ValueError:
        return False

def _list_all_teams(preferred_cwd: str) -> tuple[str, list[dict[str, Any]], str | None, str]:
    target_cwd = normalize_workspace(preferred_cwd)
    root = _teams_root_dir()
    root_real = os.path.realpath(root)
    entries: list[dict[str, Any]] = []
    if os.path.isdir(root):
        try:
            ws_names = sorted(os.listdir(root))
        except OSError:
            ws_names = []
        for ws_hash in ws_names:
            if not _WS_HASH_RE.fullmatch(ws_hash):
                continue
            ws_dir = os.path.join(root, ws_hash)
            if not os.path.isdir(ws_dir) or not _is_within_root(root_real, ws_dir):
                continue
            try:
                team_names = sorted(os.listdir(ws_dir))
            except OSError:
                team_names = []
            for name in team_names:
                tdir = os.path.join(ws_dir, name)
                if not os.path.isdir(tdir) or not _is_within_root(root_real, tdir):
                    continue
                try:
                    slug = validate_team_identifier(name, label="team name")
                except ValueError:
                    continue
                team = reconcile_team_state(tdir)
                if not team:
                    continue
                team_cwd = normalize_workspace(str(team.get("cwd") or target_cwd))
                in_current = team_cwd == target_cwd
                members = team.get("members") or {}
                _, head_seq = read_board_messages(tdir, limit=1)
                status = str(team.get("status") or "active")
                entries.append({
                    "name": slug,
                    "wsHash": ws_hash,
                    "workspaceBase": os.path.basename(team_cwd.rstrip("/")) or team_cwd or "workspace",
                    "cwd": team_cwd,
                    "inCurrentWorkspace": in_current,
                    "status": status,
                    "goal": team.get("goal") or "",
                    "baseHead": team.get("baseHead") or "",
                    "memberCount": len(members),
                    "runningCount": sum(1 for m in members.values() if m.get("status") == "running"),
                    "doneCount": sum(1 for m in members.values() if m.get("status") == "done"),
                    "mergedCount": sum(1 for m in members.values() if m.get("merged")),
                    "boardHead": head_seq,
                    "updatedAt": team.get("updatedAt") or "",
                })

    grouped: dict[tuple[int, int], list[dict[str, Any]]] = {}
    for e in entries:
        key = (0 if e.get("inCurrentWorkspace") else 1, 0 if e.get("status") == "active" else 1)
        grouped.setdefault(key, []).append(e)
    ordered: list[dict[str, Any]] = []
    for key in sorted(grouped.keys()):
        bucket = grouped[key]
        bucket.sort(key=lambda e: (str(e.get("updatedAt") or ""), str(e.get("name") or "")), reverse=True)
        ordered.extend(bucket)

    default_team: str | None = ordered[0]["name"] if ordered else None
    default_ws_hash = ""
    if ordered:
        first = ordered[0]
        if not first.get("inCurrentWorkspace"):
            default_ws_hash = str(first.get("wsHash") or "")
    return target_cwd, ordered, default_team, default_ws_hash

def _list_sessions_compact(limit: int = 40) -> list[dict[str, Any]]:
    try:
        raw_sessions = list_all_sessions(limit=limit)
    except Exception:
        return []
    out: list[dict[str, Any]] = []
    for s in raw_sessions or []:
        if not isinstance(s, dict):
            continue
        cwd_val = str(s.get("cwd") or "")
        changed = s.get("changedFiles")
        changed_count = s.get("changedFilesCount")
        if not isinstance(changed_count, int):
            changed_count = len(changed) if isinstance(changed, list) else 0
        status = str(s.get("status") or "unknown")
        out.append({
            "id": s.get("id"),
            "title": str(s.get("title") or s.get("prompt") or s.get("id") or "worker"),
            "status": status,
            "model": s.get("model") or "default",
            "provider": s.get("provider") or "",
            "cwd": cwd_val,
            "workspaceBase": os.path.basename(cwd_val.rstrip("/")) or cwd_val or "workspace",
            "worktreeBranch": s.get("worktreeBranch") or "",
            "changedFilesCount": changed_count,
            "updatedAt": s.get("updatedAt") or "",
            "durationSec": s.get("durationSec"),
            "isRunning": bool(s.get("isRunning", status == "running")),
        })
    return out

def create_team_ui_server(
    cwd: str,
    *,
    team_name: str | None = None,
    host: str = "127.0.0.1",
    port: int = 0,
) -> tuple[ThreadingHTTPServer, str, str]:
    """Create and bind a ThreadingHTTPServer for the local Team Kanban UI."""
    target_cwd, _, detected_default, detected_ws_hash = _list_all_teams(cwd)
    default_team: str | None = validate_team_identifier(team_name, label="team name") if team_name else detected_default
    default_ws_hash: str = "" if team_name else detected_ws_hash
    token = secrets.token_urlsafe(24)

    class _Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        timeout = 10

        def setup(self) -> None:
            super().setup()
            with contextlib.suppress(OSError):
                self.connection.settimeout(10)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _write_raw(self, raw: bytes) -> None:
            with contextlib.suppress(BrokenPipeError, ConnectionResetError, socket.timeout, OSError):
                self.wfile.write(raw)

        def _send_json(self, status: int, payload: dict[str, Any]) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self._write_raw(raw)

        def _send_html(self, status: int, html_text: str) -> None:
            raw = html_text.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self._write_raw(raw)

        def _validate_host(self) -> bool:
            host_hdr = (self.headers.get("Host") or "").strip()
            if not host_hdr:
                return True
            allowed = getattr(self.server, "allowed_hosts", None)
            if isinstance(allowed, set) and host_hdr.lower() not in allowed:
                self._send_json(403, {"ok": False, "error": "Forbidden Host header"})
                return False
            return True

        def _require_csrf(self) -> bool:
            origin = (self.headers.get("Origin") or "").strip()
            if origin:
                allowed_origins = getattr(self.server, "allowed_origins", None)
                if isinstance(allowed_origins, set) and origin.lower() not in allowed_origins:
                    self._send_json(403, {"ok": False, "error": "Forbidden Origin header"})
                    return False
            header = self.headers.get("X-CS-Token") or ""
            if not header or not secrets.compare_digest(header, token):
                self._send_json(403, {"ok": False, "error": "Invalid or missing X-CS-Token"})
                return False
            return True

        def _read_json_body(self) -> dict[str, Any]:
            te = (self.headers.get("Transfer-Encoding") or "").strip()
            if te:
                raise ValueError("Chunked transfer encoding is not supported.")
            raw_len = self.headers.get("Content-Length")
            if raw_len is not None:
                try:
                    length = int(raw_len.strip())
                except ValueError as exc:
                    raise ValueError("Invalid Content-Length header.") from exc
                if length < 0:
                    raise ValueError("Invalid Content-Length header.")
                if length > 1_048_576:
                    raise OverflowError("Payload too large")
            else:
                length = 0
            if length <= 0:
                return {}
            data = self.rfile.read(length)
            if not data:
                return {}
            try:
                text = data.decode("utf-8", errors="strict")
            except UnicodeDecodeError as exc:
                raise ValueError("Invalid UTF-8 request body.") from exc
            parsed = json.loads(text)
            if not isinstance(parsed, dict):
                raise ValueError("JSON body must be an object.")
            return parsed

        def _resolve_team(
            self,
            raw_team: str,
            *,
            ws_hash: str | None = None,
            require_active: bool = False,
        ) -> tuple[str | None, str | None, dict[str, Any] | None, str]:
            try:
                team_slug = validate_team_identifier(unquote(raw_team), label="team name")
            except ValueError as exc:
                self._send_json(400, {"ok": False, "error": str(exc)})
                return None, None, None, target_cwd
            if ws_hash is not None and ws_hash != "":
                if not _WS_HASH_RE.fullmatch(ws_hash):
                    self._send_json(400, {"ok": False, "error": "Invalid ws parameter; expected 16-char lowercase hex."})
                    return None, None, None, target_cwd
                root = _teams_root_dir()
                root_real = os.path.realpath(root)
                tdir = os.path.join(root, ws_hash, team_slug)
                if not _is_within_root(root_real, tdir):
                    self._send_json(404, {"ok": False, "error": f"Team '{team_slug}' not found."})
                    return None, None, None, target_cwd
                team = reconcile_team_state(tdir)
                if not team:
                    self._send_json(404, {"ok": False, "error": f"Team '{team_slug}' not found."})
                    return None, None, None, target_cwd
                team_cwd = normalize_workspace(str(team.get("cwd") or target_cwd))
            else:
                tdir = get_team_dir(target_cwd, team_slug)
                team = reconcile_team_state(tdir) or _load_team(target_cwd, team_slug)[1]
                if not team:
                    self._send_json(404, {"ok": False, "error": f"Team '{team_slug}' not found."})
                    return None, None, None, target_cwd
                team_cwd = normalize_workspace(str(team.get("cwd") or target_cwd))
            if require_active and team.get("status") != "active":
                self._send_json(409, {"ok": False, "error": f"Team '{team_slug}' is closed."})
                return None, None, None, team_cwd
            return team_slug, tdir, team, team_cwd

        def _has_encoded_slash(self) -> bool:
            raw_path = self.path.split("?", 1)[0].lower()
            return "%2f" in raw_path or "%5c" in raw_path

        def do_GET(self) -> None:  # noqa: N802
            if not self._validate_host():
                return
            if self._has_encoded_slash():
                self._send_json(400, {"ok": False, "error": "Encoded slashes are not allowed in path."})
                return
            parsed = urlparse(self.path)
            query = parse_qs(parsed.query)
            if parsed.path in ("/", ""):
                self._send_html(200, render_dashboard_html(token, target_cwd, default_team=default_team, default_ws_hash=default_ws_hash))
                return
            if parsed.path == "/api/teams":
                _, teams, def_team, def_ws_hash = _list_all_teams(target_cwd)
                self._send_json(200, {"ok": True, "cwd": target_cwd, "defaultTeam": default_team or def_team, "defaultWsHash": default_ws_hash if team_name else def_ws_hash, "teams": teams})
                return
            if parsed.path == "/api/sessions":
                sessions = _list_sessions_compact(limit=40)
                self._send_json(200, {"ok": True, "sessions": sessions})
                return
            parts = [p for p in parsed.path.split("/") if p]
            if len(parts) >= 3 and parts[0] == "api" and parts[1] == "teams":
                ws_param = (query.get("ws") or [None])[0]
                team_slug, tdir, team, _ = self._resolve_team(parts[2], ws_hash=ws_param, require_active=False)
                if team is None or tdir is None or team_slug is None:
                    return
                if len(parts) == 3:
                    audit = audit_team_contracts(team)
                    msgs, head_seq = read_board_messages(tdir, limit=100)
                    members = team.get("members") or {}
                    activity = {name: _extract_latest_activity(m.get("logPath")) for name, m in members.items()}
                    self._send_json(200, {"ok": True, "team": team, "audit": audit, "board": msgs, "boardHead": head_seq, "memberActivity": activity})
                    return
                if len(parts) == 4 and parts[3] == "diff":
                    member_arg = (query.get("member") or [None])[0]
                    member_slug: str | None = None
                    if member_arg:
                        try:
                            member_slug = validate_team_identifier(member_arg, label="member name")
                        except ValueError as exc:
                            self._send_json(400, {"ok": False, "error": str(exc)})
                            return
                    stat_only = (query.get("stat") or ["0"])[0] in ("1", "true", "yes")
                    try:
                        diff_res = collect_team_diffs(team, member_slug, stat_only=stat_only)
                    except KeyError as exc:
                        self._send_json(404, {"ok": False, "error": str(exc)})
                        return
                    self._send_json(200, {"ok": True, "team": team_slug, "baseHead": diff_res.get("baseHead"), "diffs": diff_res.get("members") or []})
                    return
                if len(parts) == 5 and parts[3] == "logs":
                    try:
                        member_slug = validate_team_identifier(unquote(parts[4]), label="member name")
                    except ValueError as exc:
                        self._send_json(400, {"ok": False, "error": str(exc)})
                        return
                    member = (team.get("members") or {}).get(member_slug)
                    if not member:
                        self._send_json(404, {"ok": False, "error": f"Member '{member_slug}' not found."})
                        return
                    try:
                        tail_n = max(0, int((query.get("tail") or ["80"])[0]))
                    except ValueError:
                        tail_n = 80
                    log_path = member.get("logPath")
                    self._send_json(200, {"ok": True, "team": team_slug, "member": member_slug, "lastReport": member.get("lastReport"), "sessionId": member.get("sessionId"), "logPath": log_path, "logTail": _read_log_tail(log_path, tail_n)})
                    return
            self._send_json(404, {"ok": False, "error": "Not found"})

        def do_POST(self) -> None:  # noqa: N802
            if not self._validate_host():
                return
            if not self._require_csrf():
                return
            if self._has_encoded_slash():
                self._send_json(400, {"ok": False, "error": "Encoded slashes are not allowed in path."})
                return
            parsed = urlparse(self.path)
            query = parse_qs(parsed.query)
            ws_param = (query.get("ws") or [None])[0]
            parts = [p for p in parsed.path.split("/") if p]
            if not (len(parts) >= 4 and parts[0] == "api" and parts[1] == "teams"):
                self._send_json(404, {"ok": False, "error": "Not found"})
                return
            try:
                body = self._read_json_body()
            except OverflowError as exc:
                self._send_json(413, {"ok": False, "error": str(exc)})
                return
            except ValueError as exc:
                self._send_json(400, {"ok": False, "error": str(exc)})
                return
            action = parts[3]
            if action == "post" and len(parts) == 4:
                team_slug, tdir, team, _ = self._resolve_team(parts[2], ws_hash=ws_param, require_active=True)
                if team is None or tdir is None or team_slug is None:
                    return
                message = str(body.get("message") or "").strip()
                if not message:
                    self._send_json(400, {"ok": False, "error": "Message cannot be empty."})
                    return
                sender = str(body.get("sender") or "coordinator").strip() or "coordinator"
                entry = post_board_message(tdir, sender, message)
                self._send_json(200, {"ok": True, "team": team_slug, "message": entry})
                return
            if action == "stop" and len(parts) == 5:
                team_slug, tdir, team, team_cwd = self._resolve_team(parts[2], ws_hash=ws_param, require_active=True)
                if team is None or tdir is None or team_slug is None:
                    return
                try:
                    member_slug = validate_team_identifier(unquote(parts[4]), label="member name")
                except ValueError as exc:
                    self._send_json(400, {"ok": False, "error": str(exc)})
                    return
                member_rec = (team.get("members") or {}).get(member_slug)
                if not member_rec:
                    self._send_json(404, {"ok": False, "error": f"Member '{member_slug}' not found."})
                    return
                result = _stop_member(team_cwd, tdir, member_slug, member_rec)
                self._send_json(200, {"ok": True, "team": team_slug, "member": member_slug, "result": result})
                return
            if action == "merge-dry-run" and len(parts) == 4:
                team_slug, tdir, team, _ = self._resolve_team(parts[2], ws_hash=ws_param, require_active=False)
                if team is None or tdir is None or team_slug is None:
                    return
                strategy = str(body.get("strategy") or "merge").strip()
                if strategy not in _ALLOWED_STRATEGIES:
                    self._send_json(400, {"ok": False, "error": f"Invalid merge strategy '{strategy}'."})
                    return
                auto_commit = bool(body.get("autoCommit", True))
                ok_merge, payload = merge_team_members(team, tdir, None, strategy=strategy, dry_run=True, auto_commit=auto_commit)
                self._send_json(200, {"ok": ok_merge, "team": team_slug, "result": payload})
                return
            self._send_json(404, {"ok": False, "error": "Not found"})

    server = ThreadingHTTPServer((host, port), _Handler)
    actual_port = server.server_address[1]
    allowed_hosts = {
        f"127.0.0.1:{actual_port}",
        f"localhost:{actual_port}",
        f"[::1]:{actual_port}",
    }
    allowed_origins = {f"http://{h}" for h in allowed_hosts}
    server.allowed_hosts = allowed_hosts  # type: ignore[attr-defined]
    server.allowed_origins = allowed_origins  # type: ignore[attr-defined]
    url = f"http://{host}:{actual_port}/"
    return server, url, token

def run_team_ui(
    cwd: str,
    *,
    team_name: str | None = None,
    port: int = 0,
    open_browser: bool = True,
) -> int:
    """Run the local Team Kanban web server until interrupted."""
    try:
        server, url, _token = create_team_ui_server(cwd, team_name=team_name, host="127.0.0.1", port=port)
    except OSError as exc:
        sys.stderr.write(f"Error: failed to bind Web UI on 127.0.0.1:{port}: {exc}\n")
        return 1
    sys.stdout.write(f"Web UI listening at {url} (Ctrl-C to stop)\n")
    sys.stdout.flush()
    if open_browser:
        threading.Thread(target=lambda: webbrowser.open(url), daemon=True).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0
