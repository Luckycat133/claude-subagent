"""Inspect Git worktrees and summarize changes made during a subagent run."""
from __future__ import annotations

import contextlib
import os
import re
import subprocess


def _run_git(target_dir: str, *args: str, text: bool = True):
    kwargs = {
        "check": False,
        "cwd": target_dir,
        "capture_output": True,
        "timeout": 5,
    }
    if text:
        kwargs["text"] = True
        kwargs["encoding"] = "utf-8"
        kwargs["errors"] = "replace"
    return subprocess.run(["git", *args], **kwargs)


def get_git_head(target_dir: str):
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        proc = _run_git(target_dir, "rev-parse", "HEAD")
        if proc.returncode == 0:
            return proc.stdout.strip()
    return None


def _is_inside_git_work_tree(target_dir: str) -> bool:
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        proc = _run_git(target_dir, "rev-parse", "--is-inside-work-tree")
        if proc.returncode == 0 and proc.stdout.strip().lower() == "true":
            return True
    return False


def _get_empty_tree_hash(target_dir: str) -> str:
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        proc = _run_git(target_dir, "hash-object", "-t", "tree", os.devnull)
        if proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout.strip()
    return "4b825dc642cb6eb9a060e54bf8d69288fbee4904"


def list_git_worktrees(target_dir: str) -> list:
    """Return list of dicts: [{'path': str, 'head': str, 'branch': str}]."""
    try:
        proc = _run_git(target_dir, "worktree", "list", "--porcelain")
        if proc.returncode != 0:
            return []
        entries = []
        current = {}
        for line in proc.stdout.splitlines():
            if not line.strip():
                if current.get("path"):
                    entries.append(current)
                current = {}
                continue
            if line.startswith("worktree "):
                current["path"] = os.path.abspath(line[len("worktree "):].strip())
            elif line.startswith("HEAD "):
                current["head"] = line[len("HEAD "):].strip()
            elif line.startswith("branch "):
                ref = line[len("branch "):].strip()
                current["branch"] = ref.replace("refs/heads/", "", 1)
        if current.get("path"):
            entries.append(current)
        return entries
    except (OSError, subprocess.SubprocessError):
        return []


def _git_branch_exists(target_dir: str, branch: str) -> bool:
    if not branch:
        return False
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        proc = _run_git(target_dir, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}")
        return proc.returncode == 0
    return False


def _detect_worktree_with_list(
    target_cwd: str, worktree_arg, pre_worktrees: list, payload: dict | None = None
) -> tuple:
    """Locate active worktree `(path, branch, post_worktrees)` created/used by `claude --worktree`."""
    if not worktree_arg:
        return None, None, None

    post_worktrees = list_git_worktrees(target_cwd)
    pre_paths = {w["path"] for w in pre_worktrees}

    if isinstance(payload, dict):
        for key in ("worktreePath", "worktree_path", "worktree"):
            val = payload.get(key)
            if isinstance(val, str) and os.path.isdir(val):
                abs_val = os.path.abspath(val)
                branch = next((w.get("branch") for w in post_worktrees if w["path"] == abs_val), None)
                return abs_val, branch, post_worktrees

    added = [w for w in post_worktrees if w["path"] not in pre_paths]

    if isinstance(worktree_arg, str) and worktree_arg.strip().lower() not in ("true", "1"):
        name = worktree_arg.strip()
        for pool in (added, post_worktrees):
            for w in pool:
                base = os.path.basename(w["path"])
                branch = w.get("branch") or ""
                if base == name or branch == name or branch.endswith(f"/{name}") or branch == f"worktree-{name}":
                    return w["path"], branch, post_worktrees
        for cand_branch in (f"worktree-{name}", name):
            if _git_branch_exists(target_cwd, cand_branch):
                return None, cand_branch, post_worktrees
        return None, None, post_worktrees

    if len(added) == 1:
        return added[0]["path"], added[0].get("branch"), post_worktrees

    if added:
        return added[-1]["path"], added[-1].get("branch"), post_worktrees

    return None, None, post_worktrees


def detect_worktree_info(target_cwd: str, worktree_arg, pre_worktrees: list, payload: dict | None = None) -> tuple:
    """Locate the active worktree (path, branch) created/used by `claude --worktree`."""
    wt_path, wt_branch, _ = _detect_worktree_with_list(target_cwd, worktree_arg, pre_worktrees, payload)
    return wt_path, wt_branch


def _parse_shortstat(output: str) -> tuple:
    m = re.search(
        r"(\d+)\s+file[s]?\s+changed"
        r"(?:,\s*(\d+)\s+insertion[s]?\(\+\))?"
        r"(?:,\s*(\d+)\s+deletion[s]?\(\-\))?",
        output or "",
    )
    if not m:
        return 0, 0, 0
    return int(m.group(1)), int(m.group(2) or 0), int(m.group(3) or 0)


def _decode_porcelain_z_records(raw_bytes: bytes) -> list:
    """Parse `git status --porcelain=v1 -z` NUL-delimited records into (status_code, path, stat_rel)."""
    entries = raw_bytes.split(b"\x00")
    records = []
    idx = 0
    while idx < len(entries):
        rec = entries[idx]
        idx += 1
        if not rec or len(rec) < 4:
            continue
        xy = rec[:2].decode("utf-8", errors="replace")
        status_code = xy.strip() or "M"
        path = rec[3:].decode("utf-8", errors="replace")
        stat_rel = path
        if ("R" in xy or "C" in xy) and idx < len(entries):
            orig_path = entries[idx].decode("utf-8", errors="replace")
            idx += 1
            if orig_path:
                stat_rel = path
                path = f"{orig_path} -> {path}"
        records.append((status_code, path, stat_rel))
    return records


def snapshot_git_state(target_dir: str):
    """Capture pre-run dirty file signatures {path: (status, mtime_ns, size)} to isolate run deltas."""
    try:
        proc = _run_git(target_dir, "status", "--porcelain=v1", "-z", text=False)
        if proc.returncode != 0:
            return None
        top_proc = _run_git(target_dir, "rev-parse", "--show-toplevel")
        stat_root = top_proc.stdout.strip() if (top_proc.returncode == 0 and top_proc.stdout.strip()) else target_dir
        snap = {}
        for status_code, path, stat_rel in _decode_porcelain_z_records(proc.stdout):
            abs_p = os.path.join(stat_root, stat_rel)
            try:
                st = os.stat(abs_p)
                sig = (status_code, st.st_mtime_ns, st.st_size)
            except OSError:
                sig = (status_code, None, None)
            snap[path] = sig
        return snap
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def get_git_changes(target_dir: str, base_head: str | None = None, pre_snapshot: dict | None = None):
    """Return compact diff summary (run-delta aware when pre_snapshot given) and per-file status list."""
    try:
        post_snap = snapshot_git_state(target_dir)
        if post_snap is None:
            return "", []
        file_items = [(sig[0], path) for path, sig in post_snap.items()]

        commit_note = ""
        current_head = get_git_head(target_dir)
        if base_head and current_head and current_head != base_head:
            rev_count = _run_git(target_dir, "rev-list", "--count", f"{base_head}..HEAD")
            c_diff = _run_git(target_dir, "diff", "--shortstat", f"{base_head}..HEAD")
            c_files, c_add, c_del = _parse_shortstat(c_diff.stdout)
            n_commits = rev_count.stdout.strip() or "1"
            commit_note = f"{n_commits} commit(s) ({c_files} file(s), +{c_add}/-{c_del})"
        elif base_head is None and current_head:
            rev_count = _run_git(target_dir, "rev-list", "--count", "HEAD")
            empty_tree = _get_empty_tree_hash(target_dir)
            c_diff = _run_git(target_dir, "diff", "--shortstat", empty_tree, "HEAD")
            c_files, c_add, c_del = _parse_shortstat(c_diff.stdout)
            n_commits = rev_count.stdout.strip() or "1"
            commit_note = f"{n_commits} commit(s) ({c_files} file(s), +{c_add}/-{c_del})"

        if pre_snapshot is not None and len(pre_snapshot) > 0:
            delta_items = [
                (sig[0], path)
                for path, sig in post_snap.items()
                if path not in pre_snapshot or pre_snapshot[path] != sig
            ]
            delta_items.extend(("R/clean", path) for path in pre_snapshot if path not in post_snap)

            parts = []
            if delta_items:
                parts.append(
                    f"{len(delta_items)} file(s) touched this run ({len(pre_snapshot)} pre-existing dirty)"
                )
            if commit_note:
                parts.append(commit_note)
            return ("; ".join(parts), delta_items) if parts else ("", [])

        added = 0
        deleted = 0
        if file_items:
            unstaged = _run_git(target_dir, "diff", "--shortstat")
            staged = _run_git(target_dir, "diff", "--cached", "--shortstat")
            _, u_add, u_del = _parse_shortstat(unstaged.stdout)
            _, s_add, s_del = _parse_shortstat(staged.stdout)
            added = u_add + s_add
            deleted = u_del + s_del

        parts = []
        if file_items:
            parts.append(f"{len(file_items)} working-tree file(s) changed, +{added}/-{deleted}")
        if commit_note:
            parts.append(commit_note)
        return ("; ".join(parts), file_items) if parts else ("", [])
    except (OSError, subprocess.SubprocessError, ValueError):
        return "", []


def capture_git_baseline(
    target_cwd: str, worktree_arg=None, prior_worktree_path: str | None = None, *, head_fn=None
) -> dict:
    """Snapshot repository HEAD, worktrees, and pre-existing dirty tree before a subagent run."""
    resolve_head = get_git_head if head_fn is None else head_fn
    base_head = resolve_head(target_cwd)
    is_git_repo = (base_head is not None) or (
        (head_fn is None or head_fn is get_git_head) and _is_inside_git_work_tree(target_cwd)
    )
    active_prior_wt = prior_worktree_path if (prior_worktree_path and os.path.isdir(prior_worktree_path)) else None
    git_snap_dir = active_prior_wt or target_cwd
    return {
        "is_git_repo": is_git_repo,
        "base_head": base_head,
        "active_prior_wt": active_prior_wt,
        "wt_base_head": resolve_head(active_prior_wt) if (is_git_repo and active_prior_wt) else base_head,
        "pre_worktrees": list_git_worktrees(target_cwd) if (is_git_repo and worktree_arg) else [],
        "pre_git_snap": None if (not is_git_repo or worktree_arg) else snapshot_git_state(git_snap_dir),
    }


def resolve_git_outcome(target_cwd: str, worktree_arg, baseline: dict, payload: dict | None = None) -> tuple:
    """Resolve post-run `(worktree_path, worktree_branch, git_inspect_dir, git_summary, git_files)`."""
    is_git_repo = baseline["is_git_repo"]
    active_prior_wt = baseline["active_prior_wt"]
    new_wt_path, new_wt_branch, post_worktrees = (
        _detect_worktree_with_list(target_cwd, worktree_arg, baseline["pre_worktrees"], payload)
        if is_git_repo
        else (None, None, None)
    )
    worktree_path = new_wt_path or active_prior_wt
    worktree_branch = new_wt_branch
    if worktree_path and not worktree_branch and is_git_repo:
        real_wt = os.path.realpath(worktree_path)
        worktrees = post_worktrees if post_worktrees is not None else list_git_worktrees(target_cwd)
        worktree_branch = next(
            (w.get("branch") for w in worktrees if os.path.realpath(w["path"]) == real_wt),
            None,
        )

    git_inspect_dir = worktree_path or target_cwd
    if not is_git_repo:
        return worktree_path, worktree_branch, git_inspect_dir, "", []

    eff_base_head = baseline["wt_base_head"] if (active_prior_wt and not new_wt_path) else baseline["base_head"]
    eff_pre_snap = None if new_wt_path else baseline["pre_git_snap"]
    git_summary, git_files = get_git_changes(git_inspect_dir, base_head=eff_base_head, pre_snapshot=eff_pre_snap)
    return worktree_path, worktree_branch, git_inspect_dir, git_summary, git_files
