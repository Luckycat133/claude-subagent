from __future__ import annotations

import html
import json
import os
from typing import Any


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
