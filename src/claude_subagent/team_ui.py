"""Zero-dependency local Web Collaboration Kanban Board for claude-subagent teams."""
from __future__ import annotations

import contextlib
import html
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


def _json_escape_for_script(payload: Any) -> str:
    raw = json.dumps(payload, ensure_ascii=False)
    return raw.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")


def render_dashboard_html(
    token: str,
    cwd: str,
    default_team: str | None = None,
    default_ws_hash: str = "",
) -> str:
    """Render the self-contained dark-glass Kanban & Collaboration Dashboard HTML."""
    safe_token = html.escape(token or "", quote=True)
    safe_cwd = html.escape(cwd or "", quote=True)
    safe_cwd_base = html.escape(os.path.basename(cwd.rstrip("/")) or cwd or "workspace", quote=True)
    boot_json = _json_escape_for_script({
        "token": token or "",
        "cwd": cwd or "",
        "defaultTeam": default_team or "",
        "defaultWsHash": default_ws_hash or "",
    })
    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta name="csrf-token" content="{safe_token}">
  <title>claude-subagent · Team Kanban</title>
  <style>
    :root {{
      --bg: #0b0f17;
      --panel: rgba(17, 24, 39, 0.82);
      --panel-strong: #111827;
      --card: rgba(24, 33, 51, 0.88);
      --border: rgba(148, 163, 184, 0.16);
      --border-strong: rgba(148, 163, 184, 0.28);
      --text: #e6edf3;
      --muted: #8b949e;
      --accent: #58a6ff;
      --green: #3fb950;
      --green-bg: rgba(63, 185, 80, 0.14);
      --red: #f85149;
      --red-bg: rgba(248, 81, 73, 0.15);
      --amber: #d29922;
      --amber-bg: rgba(210, 153, 34, 0.15);
      --purple: #a371f7;
      --purple-bg: rgba(163, 113, 247, 0.15);
      --mono: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, "Liberation Mono", monospace;
      --sans: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
    }}
    * {{ box-sizing: border-box; }}
    html, body {{
      margin: 0;
      height: 100%;
      background: radial-gradient(circle at 15% 0%, rgba(56, 139, 253, 0.12), transparent 45%),
                  radial-gradient(circle at 85% 10%, rgba(163, 113, 247, 0.10), transparent 40%),
                  var(--bg);
      color: var(--text);
      font-family: var(--sans);
      font-size: 13px;
      line-height: 1.45;
    }}
    .app {{
      display: grid;
      grid-template-columns: 248px 1fr;
      min-height: 100vh;
    }}
    .sidebar {{
      border-right: 1px solid var(--border);
      background: var(--panel);
      backdrop-filter: blur(14px);
      padding: 16px 12px;
      display: flex;
      flex-direction: column;
      gap: 14px;
    }}
    .ws-box {{
      padding: 10px 12px;
      border: 1px solid var(--border);
      border-radius: 10px;
      background: rgba(11, 15, 23, 0.55);
    }}
    .ws-label {{
      font-size: 10px;
      text-transform: uppercase;
      letter-spacing: 0.08em;
      color: var(--muted);
    }}
    .ws-name {{
      font-family: var(--mono);
      font-weight: 600;
      font-size: 13px;
      margin-top: 2px;
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
    }}
    .section-title {{
      font-size: 11px;
      text-transform: uppercase;
      letter-spacing: 0.06em;
      color: var(--muted);
      padding: 0 6px;
    }}
    .team-list {{
      display: flex;
      flex-direction: column;
      gap: 6px;
      flex: 1;
      overflow-y: auto;
    }}
    .team-item {{
      border: 1px solid transparent;
      border-radius: 8px;
      padding: 8px 10px;
      cursor: pointer;
      background: transparent;
      color: var(--text);
      text-align: left;
      display: flex;
      flex-direction: column;
      gap: 4px;
    }}
    .team-item:hover {{ background: rgba(148, 163, 184, 0.08); }}
    .team-item.active {{ border-color: var(--accent); background: rgba(88, 166, 255, 0.12); }}
    .team-row {{ display: flex; align-items: center; justify-content: space-between; gap: 6px; }}
    .badge {{ font-size: 10px; font-family: var(--mono); padding: 1px 6px; border-radius: 999px; border: 1px solid var(--border); }}
    .badge.active {{ color: var(--green); background: var(--green-bg); border-color: rgba(63,185,80,0.35); }}
    .badge.closed {{ color: var(--muted); background: rgba(139,148,158,0.12); }}
    .toggle-row {{ display: flex; align-items: center; justify-content: space-between; padding: 8px 10px; border-top: 1px solid var(--border); font-size: 12px; color: var(--muted); }}
    .main {{ display: flex; flex-direction: column; min-width: 0; padding: 16px 20px 28px; gap: 14px; }}
    .header {{ border: 1px solid var(--border); border-radius: 12px; background: var(--panel); backdrop-filter: blur(14px); padding: 14px 16px; display: flex; flex-direction: column; gap: 10px; }}
    .header-top {{ display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 10px; }}
    .header-title {{ display: flex; align-items: center; gap: 10px; font-size: 17px; font-weight: 600; }}
    .mono {{ font-family: var(--mono); }}
    .muted {{ color: var(--muted); }}
    .actions {{ display: flex; gap: 8px; flex-wrap: wrap; }}
    button {{ font-family: var(--sans); font-size: 12px; color: var(--text); background: var(--card); border: 1px solid var(--border-strong); border-radius: 7px; padding: 6px 11px; cursor: pointer; }}
    button:hover {{ border-color: var(--accent); }}
    button.primary {{ background: rgba(88, 166, 255, 0.18); border-color: var(--accent); }}
    button.danger {{ background: var(--red-bg); border-color: rgba(248, 81, 73, 0.5); color: #ffa198; }}
    .progress-wrap {{ display: flex; align-items: center; gap: 10px; }}
    .progress-bar {{ flex: 1; height: 7px; border-radius: 999px; background: rgba(148, 163, 184, 0.16); overflow: hidden; }}
    .progress-fill {{ height: 100%; width: 0%; background: linear-gradient(90deg, var(--accent), var(--green)); transition: width 0.25s ease; }}
    .contract-banner {{ border-radius: 8px; padding: 8px 12px; font-family: var(--mono); font-size: 12px; border: 1px solid var(--border); }}
    .contract-banner.clean {{ color: var(--green); background: var(--green-bg); border-color: rgba(63, 185, 80, 0.35); }}
    .contract-banner.violations {{ color: #ffa198; background: var(--red-bg); border-color: rgba(248, 81, 73, 0.45); }}
    .kanban {{ display: grid; grid-template-columns: repeat(4, minmax(210px, 1fr)); gap: 12px; align-items: start; }}
    @media (max-width: 1100px) {{ .app {{ grid-template-columns: 1fr; }} .kanban {{ grid-template-columns: repeat(2, minmax(210px, 1fr)); }} }}
    .col {{ border: 1px solid var(--border); border-radius: 12px; background: var(--panel); padding: 10px; display: flex; flex-direction: column; gap: 8px; min-height: 220px; }}
    .col-header {{ display: flex; align-items: center; justify-content: space-between; font-size: 12px; font-weight: 600; padding: 2px 4px; }}
    .col-cards {{ display: flex; flex-direction: column; gap: 8px; }}
    .card {{ border: 1px solid var(--border); border-radius: 9px; background: var(--card); padding: 10px; cursor: pointer; display: flex; flex-direction: column; gap: 6px; }}
    .card:hover {{ border-color: var(--accent); }}
    .card.selected {{ border-color: var(--accent); box-shadow: 0 0 0 1px var(--accent); }}
    .dot {{ width: 8px; height: 8px; border-radius: 50%; display: inline-block; margin-right: 6px; }}
    .dot.running {{ background: var(--amber); }}
    .dot.done {{ background: var(--green); }}
    .dot.merged {{ background: var(--purple); }}
    .dot.failed {{ background: var(--red); }}
    .meta {{ display: flex; flex-wrap: wrap; gap: 6px; font-family: var(--mono); font-size: 11px; color: var(--muted); }}
    .board-panel {{ border: 1px solid var(--border); border-radius: 12px; background: var(--panel); padding: 14px 16px; display: flex; flex-direction: column; gap: 10px; }}
    .board-feed {{ max-height: 260px; overflow-y: auto; display: flex; flex-direction: column; gap: 6px; }}
    .msg-row {{ display: flex; align-items: baseline; gap: 8px; padding: 6px 8px; border-radius: 7px; background: rgba(11, 15, 23, 0.45); font-size: 12px; }}
    .sender-pill {{ font-family: var(--mono); font-size: 11px; padding: 1px 7px; border-radius: 999px; background: rgba(88, 166, 255, 0.16); color: var(--accent); white-space: nowrap; }}
    .mention-pill {{ font-family: var(--mono); font-size: 11px; padding: 0 5px; border-radius: 5px; background: var(--purple-bg); color: #d2a8ff; }}
    .post-form {{ display: flex; gap: 8px; }}
    .post-form input {{ flex: 1; background: rgba(11, 15, 23, 0.75); border: 1px solid var(--border-strong); border-radius: 7px; color: var(--text); padding: 8px 10px; font-size: 12px; }}
    .drawer {{ position: fixed; top: 0; right: 0; width: min(560px, 95vw); height: 100vh; background: var(--panel-strong); border-left: 1px solid var(--border-strong); box-shadow: -16px 0 40px rgba(0, 0, 0, 0.55); z-index: 40; display: none; flex-direction: column; padding: 16px; gap: 12px; }}
    .drawer.open {{ display: flex; }}
    .tabs {{ display: flex; gap: 6px; border-bottom: 1px solid var(--border); padding-bottom: 8px; }}
    .tab.active {{ border-color: var(--accent); color: var(--accent); }}
    .drawer-body {{ flex: 1; overflow: auto; font-family: var(--mono); font-size: 12px; white-space: pre-wrap; background: rgba(11, 15, 23, 0.7); border: 1px solid var(--border); border-radius: 8px; padding: 12px; }}
    .diff-line {{ display: block; }}
    .diff-add {{ color: var(--green); }}
    .diff-del {{ color: var(--red); }}
    .diff-hunk {{ color: var(--accent); }}
  </style>
</head>
<body>
  <div class="app">
    <aside class="sidebar">
      <div class="ws-box" title="{safe_cwd}">
        <div class="ws-label">Workspace</div>
        <div class="ws-name">{safe_cwd_base}</div>
      </div>
      <div class="section-title">Views</div>
      <button id="sessions-view-btn" type="button" class="team-item">
        <div class="team-row"><span>Live Workers (All Runs)</span><span id="sessions-badge" class="badge">0</span></div>
      </button>
      <div class="section-title">Teams</div>
      <div id="team-list" class="team-list"></div>
      <div class="toggle-row">
        <label><input id="auto-refresh" type="checkbox" checked> Auto-refresh (1.5s)</label>
      </div>
    </aside>
    <main class="main">
      <section class="header">
        <div class="header-top">
          <div class="header-title">
            <span id="active-team-name" class="mono">loading...</span>
            <span id="active-team-status" class="badge closed">-</span>
          </div>
          <div class="actions">
            <button id="refresh-btn" type="button">Refresh</button>
            <button id="dry-run-btn" type="button" class="primary">Merge Dry-Run</button>
          </div>
        </div>
        <div id="active-goal" class="muted"></div>
        <div class="progress-wrap">
          <span class="mono muted">Base HEAD: <span id="base-head">-</span></span>
          <div class="progress-bar"><div id="progress-fill" class="progress-fill"></div></div>
          <span id="progress-label" class="mono">0/0</span>
        </div>
        <div id="contract-banner" class="contract-banner clean">Contract: checking...</div>
        <div id="action-banner" class="contract-banner" style="display:none;"></div>
      </section>
      <section id="kanban" class="kanban">
        <div class="col" data-col="running"><div class="col-header"><span>Running</span><span id="count-running" class="badge">0</span></div><div class="col-cards" id="cards-running"></div></div>
        <div class="col" data-col="done"><div class="col-header"><span>Done</span><span id="count-done" class="badge">0</span></div><div class="col-cards" id="cards-done"></div></div>
        <div class="col" data-col="merged"><div class="col-header"><span>Merged</span><span id="count-merged" class="badge">0</span></div><div class="col-cards" id="cards-merged"></div></div>
        <div class="col" data-col="failed"><div class="col-header"><span>Failed / Stopped</span><span id="count-failed" class="badge">0</span></div><div class="col-cards" id="cards-failed"></div></div>
      </section>
      <section class="board-panel">
        <div class="col-header"><span>Shared Message Board</span><span id="board-head" class="mono muted">head=#0</span></div>
        <div id="board-feed" class="board-feed"></div>
        <form id="post-form" class="post-form">
          <input id="post-input" type="text" placeholder="Post message to board..." autocomplete="off">
          <button type="submit" class="primary">Post as coordinator</button>
        </form>
      </section>
    </main>
  </div>
  <aside id="drawer" class="drawer" aria-label="Member Inspector">
    <div class="header-top">
      <div><div id="drawer-title" class="mono" style="font-size:15px;font-weight:600;">Member</div><div id="drawer-meta" class="muted mono" style="font-size:11px;"></div></div>
      <div class="actions"><button id="stop-member-btn" type="button" class="danger" style="display:none;">Stop Member</button><button id="close-drawer-btn" type="button">Close</button></div>
    </div>
    <div class="tabs">
      <button type="button" class="tab active" data-tab="report">Report</button>
      <button type="button" class="tab" data-tab="logs">Live Logs</button>
      <button type="button" class="tab" data-tab="diff">Diff</button>
    </div>
    <div id="drawer-body" class="drawer-body"></div>
  </aside>
  <script id="boot-data" type="application/json">{boot_json}</script>
  <script>
  (() => {{
    const boot = JSON.parse(document.getElementById("boot-data").textContent || "{{}}");
    const csrfToken = boot.token || "";
    let currentTeam = boot.defaultTeam || "";
    let currentWsHash = boot.defaultWsHash || "";
    let viewMode = "team";
    let userSelectedView = false;
    let selectedMember = "";
    let activeTab = "report";
    let currentDetail = null;
    let pollTimer = null;
    let refreshInFlight = false;
    function teamQuery() {{ return currentWsHash ? ("?ws=" + encodeURIComponent(currentWsHash)) : ""; }}
    function showActionBanner(kind, text) {{
      const banner = document.getElementById("action-banner");
      banner.className = "contract-banner " + (kind || "clean");
      banner.textContent = text;
      banner.style.display = "block";
    }}
    function el(tag, className, text) {{
      const node = document.createElement(tag);
      if (className) node.className = className;
      if (text !== undefined && text !== null) node.textContent = String(text);
      return node;
    }}
    async function apiGet(path) {{
      const resp = await fetch(path, {{ cache: "no-store" }});
      const raw = await resp.text();
      let data = {{}};
      try {{ data = raw ? JSON.parse(raw) : {{}}; }} catch {{}}
      if (!resp.ok) throw new Error(data.error || ("HTTP " + resp.status));
      return data;
    }}
    async function apiPost(path, body) {{
      const resp = await fetch(path, {{ method: "POST", headers: {{ "Content-Type": "application/json", "X-CS-Token": csrfToken }}, body: JSON.stringify(body || {{}}) }});
      const raw = await resp.text();
      let data = {{}};
      try {{ data = raw ? JSON.parse(raw) : {{}}; }} catch {{}}
      if (!resp.ok) throw new Error(data.error || ("HTTP " + resp.status));
      return data;
    }}
    function renderTeamList(teams) {{
      const list = document.getElementById("team-list");
      list.replaceChildren();
      if (!teams.length) {{ list.appendChild(el("div", "muted", "No teams yet.")); return; }}
      for (const t of teams) {{
        const isSelected = viewMode === "team" && t.name === currentTeam && (t.wsHash || "") === currentWsHash;
        const btn = el("button", "team-item" + (isSelected ? " active" : ""));
        btn.type = "button";
        const top = el("div", "team-row");
        top.appendChild(el("span", "mono", t.name));
        top.appendChild(el("span", "badge " + (t.status === "active" ? "active" : "closed"), t.status));
        btn.appendChild(top);
        const sub = t.inCurrentWorkspace ? `${{t.memberCount}} members · #${{t.boardHead}}` : `${{t.workspaceBase || "other"}} · ${{t.memberCount}}m`;
        btn.appendChild(el("div", "muted mono", sub));
        btn.addEventListener("click", () => {{ viewMode = "team"; userSelectedView = true; currentTeam = t.name; currentWsHash = t.wsHash || ""; selectedMember = ""; closeDrawer(); refreshAll(); }});
        list.appendChild(btn);
      }}
    }}
    function renderBoard(messages, headSeq) {{
      const feed = document.getElementById("board-feed");
      document.getElementById("board-head").textContent = "head=#" + (headSeq || 0);
      feed.replaceChildren();
      if (!messages || !messages.length) {{ feed.appendChild(el("div", "muted", "No messages yet.")); return; }}
      for (const m of messages) {{
        const row = el("div", "msg-row");
        row.appendChild(el("span", "mono muted", "#" + (m.seq || "")));
        row.appendChild(el("span", "sender-pill", m.sender || "agent"));
        const textSpan = el("span");
        for (const p of String(m.text || "").split(/(@[A-Za-z0-9._-]+)/g)) {{
          if (!p) continue;
          if (/^@[A-Za-z0-9._-]+$/.test(p)) textSpan.appendChild(el("span", "mention-pill", p));
          else textSpan.appendChild(document.createTextNode(p));
        }}
        row.appendChild(textSpan);
        feed.appendChild(row);
      }}
    }}
    function renderContract(audit) {{
      const banner = document.getElementById("contract-banner");
      const a = audit || {{}};
      const prot = Array.isArray(a.protectedViolations) ? a.protectedViolations : [];
      const own = Array.isArray(a.ownershipViolations) ? a.ownershipViolations : [];
      const ov = Array.isArray(a.overlaps) ? a.overlaps : [];
      const items = [
        ...prot.map(v => `protected: @${{v.member || "?"}} -> ${{v.path || ""}} (${{v.rule || "protected"}})`),
        ...own.map(v => `ownership: @${{v.member || "?"}} -> ${{v.path || ""}}`),
        ...ov.map(v => `overlap: ${{v.path || ""}} (${{(v.members || []).join(",")}})`),
      ];
      if (a.ok !== false && !items.length) {{
        banner.className = "contract-banner clean";
        banner.textContent = "Integration Contract: CLEAN";
        return;
      }}
      banner.className = "contract-banner violations";
      const total = items.length || 1;
      banner.textContent = `VIOLATIONS (${{total}}): ` + (items.length ? items.join(" | ") : (a.error || "contract audit failed"));
    }}
    function renderKanban(team, memberActivity, audit) {{
      const cols = {{ running: [], done: [], merged: [], failed: [] }};
      const members = (team && team.members) || {{}};
      const auditMembers = (audit && audit.members) || {{}};
      const names = Object.keys(members).sort();
      for (const name of names) {{
        const m = members[name] || {{}};
        let bucket = "failed";
        if (m.merged) bucket = "merged";
        else if (m.status === "running") bucket = "running";
        else if (m.status === "done") bucket = "done";
        cols[bucket].push({{ name, ...m }});
      }}
      const total = names.length;
      const completed = cols.done.length + cols.merged.length;
      document.getElementById("progress-label").textContent = `${{completed}}/${{total}}`;
      document.getElementById("progress-fill").style.width = total ? `${{Math.round((completed / total) * 100)}}%` : "0%";
      for (const key of ["running", "done", "merged", "failed"]) {{
        const container = document.getElementById("cards-" + key);
        document.getElementById("count-" + key).textContent = String(cols[key].length);
        container.replaceChildren();
        for (const m of cols[key]) {{
          const card = el("div", "card" + (m.name === selectedMember ? " selected" : ""));
          const top = el("div", "team-row");
          const title = el("span", "mono");
          title.appendChild(el("span", "dot " + key));
          title.appendChild(document.createTextNode("@" + m.name));
          top.appendChild(title);
          top.appendChild(el("span", "badge", m.role || m.status || key));
          card.appendChild(top);
          const am = auditMembers[m.name] || {{}};
          const liveChanged = Array.isArray(am.changedFiles) ? am.changedFiles : (Array.isArray(m.changedFiles) ? m.changedFiles : []);
          const changedCount = liveChanged.length;
          const owns = Array.isArray(m.owns) && m.owns.length ? m.owns.join(",") : "*";
          const branch = m.worktreeBranch || (m.worktree ? "worktree-" + m.name : "shared");
          card.appendChild(el("div", "meta", [m.model || "default", branch, "owns=" + owns, "changed=" + changedCount].join(" · ")));
          const activity = (memberActivity && memberActivity[m.name]) || m.note || m.lastReport || "";
          if (activity) card.appendChild(el("div", "muted", String(activity).slice(0, 140)));
          card.addEventListener("click", () => openInspector(m.name));
          container.appendChild(card);
        }}
      }}
    }}
    function closeDrawer() {{ document.getElementById("drawer").classList.remove("open"); }}
    async function renderDrawerTab() {{
      if (!currentTeam || !selectedMember) return;
      const body = document.getElementById("drawer-body");
      body.replaceChildren(el("span", "muted", "Loading..."));
      try {{
        if (activeTab === "report") {{
          const d = await apiGet(`/api/teams/${{encodeURIComponent(currentTeam)}}/logs/${{encodeURIComponent(selectedMember)}}` + teamQuery() + (teamQuery() ? "&tail=80" : "?tail=80"));
          body.textContent = d.lastReport || "(No report recorded yet.)";
        }} else if (activeTab === "logs") {{
          const d = await apiGet(`/api/teams/${{encodeURIComponent(currentTeam)}}/logs/${{encodeURIComponent(selectedMember)}}` + teamQuery() + (teamQuery() ? "&tail=80" : "?tail=80"));
          body.textContent = d.logTail || "(No log lines recorded yet.)";
        }} else if (activeTab === "diff") {{
          const d = await apiGet(`/api/teams/${{encodeURIComponent(currentTeam)}}/diff` + teamQuery() + (teamQuery() ? "&member=" : "?member=") + encodeURIComponent(selectedMember));
          const text = (d.diffs || []).map(x => x.diff || x.stat || "").join("\\n\\n") || "(No diff.)";
          body.replaceChildren();
          for (const line of text.split("\\n")) {{
            const cls = line.startsWith("+++") || line.startsWith("---") ? "diff-line" : line.startsWith("+") ? "diff-line diff-add" : line.startsWith("-") ? "diff-line diff-del" : line.startsWith("@@") ? "diff-line diff-hunk" : "diff-line";
            body.appendChild(el("span", cls, line));
          }}
        }}
      }} catch (err) {{ body.textContent = "Error: " + err.message; }}
    }}
    async function openInspector(memberName) {{
      selectedMember = memberName;
      document.getElementById("drawer").classList.add("open");
      document.getElementById("drawer-title").textContent = "@" + memberName;
      const m = ((currentDetail && currentDetail.team && currentDetail.team.members) || {{}})[memberName] || {{}};
      document.getElementById("drawer-meta").textContent = `status=${{m.status || "-"}} · model=${{m.model || "default"}}`;
      document.getElementById("stop-member-btn").style.display = m.status === "running" ? "inline-block" : "none";
      await renderDrawerTab();
    }}
    function renderSessionsKanban(sessions) {{
      const cols = {{ running: [], done: [], merged: [], failed: [] }};
      for (const s of sessions || []) {{
        const st = String(s.status || "").toLowerCase();
        let bucket = "failed";
        if (st === "running" || s.isRunning) bucket = "running";
        else if (st === "completed" || st === "done") bucket = "done";
        cols[bucket].push(s);
      }}
      const total = (sessions || []).length;
      const completed = cols.done.length;
      document.getElementById("progress-label").textContent = `${{completed}}/${{total}}`;
      document.getElementById("progress-fill").style.width = total ? `${{Math.round((completed / total) * 100)}}%` : "0%";
      for (const key of ["running", "done", "merged", "failed"]) {{
        const container = document.getElementById("cards-" + key);
        document.getElementById("count-" + key).textContent = String(cols[key].length);
        container.replaceChildren();
        for (const s of cols[key]) {{
          const card = el("div", "card");
          const top = el("div", "team-row");
          const title = el("span", "mono");
          title.appendChild(el("span", "dot " + key));
          title.appendChild(document.createTextNode(s.title || s.id || "worker"));
          top.appendChild(title);
          top.appendChild(el("span", "badge", s.status || key));
          card.appendChild(top);
          const meta = [s.model || "default", s.workspaceBase || "ws", `changed=${{s.changedFilesCount || 0}}`];
          if (s.durationSec !== null && s.durationSec !== undefined) meta.push(`${{s.durationSec}}s`);
          card.appendChild(el("div", "meta", meta.join(" · ")));
          container.appendChild(card);
        }}
      }}
    }}
    async function refreshAll() {{
      if (refreshInFlight) return;
      refreshInFlight = true;
      try {{
        const [listRes, sessRes] = await Promise.all([
          apiGet("/api/teams"),
          apiGet("/api/sessions").catch(() => ({{ ok: true, sessions: [] }})),
        ]);
        const teams = listRes.teams || [];
        const sessions = sessRes.sessions || [];
        const runningSess = sessions.filter(s => s.isRunning || s.status === "running").length;
        const sessBadge = document.getElementById("sessions-badge");
        sessBadge.textContent = runningSess ? `${{runningSess}}/${{sessions.length}}` : String(sessions.length);
        const sessBtn = document.getElementById("sessions-view-btn");
        if (viewMode === "sessions") sessBtn.classList.add("active"); else sessBtn.classList.remove("active");

        if (!currentTeam && listRes.defaultTeam) {{
          currentTeam = listRes.defaultTeam;
          currentWsHash = listRes.defaultWsHash || "";
          const match = teams.find(t => t.name === currentTeam && (!currentWsHash || (t.wsHash || "") === currentWsHash));
          if (match) currentWsHash = match.wsHash || "";
        }}
        if (currentTeam && viewMode === "team") {{
          const match = teams.find(t => t.name === currentTeam && (!currentWsHash || (t.wsHash || "") === currentWsHash));
          if (match) {{
            currentWsHash = match.wsHash || "";
          }} else if (!userSelectedView && teams.length > 0) {{
            currentTeam = teams[0].name;
            currentWsHash = teams[0].wsHash || "";
          }}
        }}
        if (!currentTeam && sessions.length > 0 && viewMode !== "sessions" && !userSelectedView) {{
          viewMode = "sessions";
          sessBtn.classList.add("active");
        }}
        renderTeamList(teams);

        const dryBtn = document.getElementById("dry-run-btn");
        const boardPanel = document.querySelector(".board-panel");
        const postForm = document.getElementById("post-form");
        if (viewMode === "sessions") {{
          currentDetail = null;
          dryBtn.style.display = "none";
          if (boardPanel) boardPanel.style.display = "none";
          postForm.style.display = "none";
          document.getElementById("active-team-name").textContent = "Live Workers · All Workspaces";
          const badge = document.getElementById("active-team-status");
          badge.textContent = runningSess ? "live" : "runs";
          badge.className = "badge " + (runningSess ? "active" : "closed");
          document.getElementById("active-goal").textContent = `${{sessions.length}} recent subagent run(s)`;
          document.getElementById("base-head").textContent = "-";
          const banner = document.getElementById("contract-banner");
          banner.className = "contract-banner clean";
          banner.textContent = sessions.length ? "Live Workers · All Workspaces" : "Ready — just chat with your coordinator AI. Teams and workers appear here automatically as they run.";
          renderSessionsKanban(sessions);
          renderBoard([], 0);
          return;
        }}

        if (!currentTeam) {{
          dryBtn.style.display = "none";
          if (boardPanel) boardPanel.style.display = "none";
          postForm.style.display = "none";
          document.getElementById("active-team-name").textContent = "Ready";
          const badge = document.getElementById("active-team-status");
          badge.textContent = "idle";
          badge.className = "badge closed";
          document.getElementById("active-goal").textContent = "";
          document.getElementById("base-head").textContent = "-";
          const banner = document.getElementById("contract-banner");
          banner.className = "contract-banner clean";
          banner.textContent = "Ready — just chat with your coordinator AI. Teams and workers appear here automatically as they run.";
          renderKanban({{ members: {{}} }}, {{}}, {{ ok: true }});
          renderBoard([], 0);
          return;
        }}
        dryBtn.style.display = "inline-block";
        if (boardPanel) boardPanel.style.display = "flex";
        postForm.style.display = "flex";
        const detail = await apiGet(`/api/teams/${{encodeURIComponent(currentTeam)}}` + teamQuery());
        currentDetail = detail;
        const team = detail.team || {{}};
        document.getElementById("active-team-name").textContent = team.name || currentTeam;
        const status = team.status || "active";
        const badge = document.getElementById("active-team-status");
        badge.textContent = status;
        badge.className = "badge " + (status === "active" ? "active" : "closed");
        document.getElementById("active-goal").textContent = team.goal || "";
        document.getElementById("base-head").textContent = (team.baseHead || "-").slice(0, 12);
        renderContract(detail.audit);
        renderKanban(team, detail.memberActivity || {{}}, detail.audit);
        renderBoard(detail.board || [], detail.boardHead || 0);
      }} catch (err) {{
        const banner = document.getElementById("contract-banner");
        banner.className = "contract-banner violations";
        banner.textContent = "Error: " + err.message;
      }} finally {{
        refreshInFlight = false;
      }}
    }}
    document.getElementById("sessions-view-btn").addEventListener("click", () => {{ viewMode = "sessions"; userSelectedView = true; selectedMember = ""; closeDrawer(); refreshAll(); }});
    document.getElementById("refresh-btn").addEventListener("click", refreshAll);
    document.getElementById("close-drawer-btn").addEventListener("click", closeDrawer);
    document.querySelectorAll(".tab").forEach(btn => {{ btn.addEventListener("click", () => {{ document.querySelectorAll(".tab").forEach(b => b.classList.remove("active")); btn.classList.add("active"); activeTab = btn.dataset.tab || "report"; renderDrawerTab(); }}); }});
    document.getElementById("stop-member-btn").addEventListener("click", async () => {{
      if (!currentTeam || !selectedMember) return;
      try {{
        await apiPost(`/api/teams/${{encodeURIComponent(currentTeam)}}/stop/${{encodeURIComponent(selectedMember)}}` + teamQuery(), {{}});
        showActionBanner("clean", `Stopped @${{selectedMember}}`);
        await refreshAll();
        await openInspector(selectedMember);
      }} catch (err) {{
        showActionBanner("violations", "Stop failed: " + err.message);
      }}
    }});
    document.getElementById("dry-run-btn").addEventListener("click", async () => {{
      if (!currentTeam) return;
      try {{
        const res = await apiPost(`/api/teams/${{encodeURIComponent(currentTeam)}}/merge-dry-run` + teamQuery(), {{ autoCommit: true, strategy: "merge" }});
        const r = res.result || {{}};
        const members = Array.isArray(r.members) ? r.members : [];
        const summary = members.length ? members.map(m => `${{m.member || m.name || "?"}}:${{m.status || "ok"}}`).join(", ") : (r.error || r.message || "");
        if (res.ok) {{
          showActionBanner("clean", "Dry-Run OK" + (summary ? ": " + summary : ""));
        }} else {{
          showActionBanner("violations", "Dry-Run FAILED" + (summary ? ": " + summary : ""));
        }}
      }} catch (err) {{
        showActionBanner("violations", "Dry-Run error: " + err.message);
      }}
    }});
    document.getElementById("post-form").addEventListener("submit", async (ev) => {{
      ev.preventDefault();
      if (!currentTeam) return;
      const input = document.getElementById("post-input");
      const msg = (input.value || "").trim();
      if (!msg) return;
      try {{
        await apiPost(`/api/teams/${{encodeURIComponent(currentTeam)}}/post` + teamQuery(), {{ message: msg, sender: "coordinator" }});
        input.value = "";
        showActionBanner("clean", "Posted to board.");
        await refreshAll();
      }} catch (err) {{
        showActionBanner("violations", "Post failed: " + err.message);
      }}
    }});
    function syncPolling() {{ if (pollTimer) {{ clearInterval(pollTimer); pollTimer = null; }} if (document.getElementById("auto-refresh").checked) pollTimer = setInterval(refreshAll, 1500); }}
    document.getElementById("auto-refresh").addEventListener("change", syncPolling);
    refreshAll();
    syncPolling();
  }})();
  </script>
</body>
</html>
"""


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
        sys.stderr.write(f"Error: failed to bind Team Kanban UI on 127.0.0.1:{port}: {exc}\n")
        return 1
    sys.stdout.write(f"Team Kanban UI listening at {url} (Ctrl-C to stop)\n")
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
