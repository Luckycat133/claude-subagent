"""Integration contract auditing and lightweight git worktree inspection for teams."""
from __future__ import annotations

import fnmatch
import os
import posixpath
import subprocess

from .file_storage import normalize_workspace


def _normalize_posix_path(raw: str) -> str:
    text = str(raw or "").replace("\\", "/").strip()
    if not text:
        return ""
    trailing_slash = text.endswith("/")
    norm = posixpath.normpath(text)
    if norm in (".", "/"):
        return ""
    while norm.startswith("./"):
        norm = norm[2:]
    norm = norm.lstrip("/")
    if trailing_slash and norm:
        return norm + "/"
    return norm


def _match_path_rule(rel_path: str, pattern: str) -> bool:
    """Match a repo-relative POSIX path against a glob, exact file, or directory prefix."""
    norm_path = _normalize_posix_path(rel_path).rstrip("/")
    norm_pat = _normalize_posix_path(pattern)
    if not norm_path or not norm_pat:
        return False
    if norm_pat.endswith("/"):
        return norm_path.startswith(norm_pat)
    if any(ch in norm_pat for ch in ("*", "?", "[")):
        if "/" in norm_pat:
            return fnmatch.fnmatchcase(norm_path, norm_pat)
        return fnmatch.fnmatchcase(norm_path, norm_pat) or fnmatch.fnmatchcase(posixpath.basename(norm_path), norm_pat)
    return norm_path == norm_pat or norm_path.startswith(norm_pat + "/")


def _expand_git_change_paths(raw_path: str) -> list[str]:
    """Expand git path strings (including text-mode staged renames `old -> new`) into clean paths."""
    text = str(raw_path or "").strip()
    if not text:
        return []
    parts = text.split(" -> ", 1) if " -> " in text else [text]
    out: list[str] = []
    for part in parts:
        cleaned = part.strip()
        if len(cleaned) >= 2 and cleaned[0] == '"' and cleaned[-1] == '"':
            cleaned = cleaned[1:-1]
        if cleaned and cleaned not in out:
            out.append(cleaned)
    return out


def _is_ephemeral_worktree_artifact(rel_path: str, repo_cwd: str | None = None) -> bool:
    """Ignore Claude Code's internal `.claude/worktrees` container so sibling `-w` runs don't pollute audits."""
    norm = _normalize_posix_path(rel_path).rstrip("/")
    if not norm:
        return True
    if norm == ".claude/worktrees" or norm.startswith(".claude/worktrees/"):
        return True
    if norm == ".claude" and repo_cwd:
        claude_dir = os.path.join(repo_cwd, ".claude")
        if not os.path.isdir(claude_dir):
            return True
        try:
            entries = {e for e in os.listdir(claude_dir) if e != ".DS_Store"}
        except OSError:
            return False
        return entries <= {"worktrees"}
    return False


def _git_committed_files_since(
    repo_dir: str,
    base_head: str | None,
    *,
    ref: str = "HEAD",
) -> set[str] | None:
    """Return repo-relative paths modified in `base_head..ref` with `--no-renames`, or `None` on git error."""
    if not base_head or not ref:
        return None
    try:
        proc = subprocess.run(
            ["git", "-c", "core.quotepath=false", "diff", "--name-only", "--no-renames", "-z", f"{base_head}..{ref}"],
            cwd=repo_dir,
            check=False,
            capture_output=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    if not proc.stdout:
        return set()
    raw = proc.stdout.decode("utf-8", errors="replace")
    return {item for item in raw.split("\0") if item}


def _git_uncommitted_files(worktree_dir: str) -> set[str] | None:
    """Return uncommitted/untracked files using fast `git status --porcelain -uall -z`.

    Returns `None` if `worktree_dir` is not a readable git work tree.
    """
    try:
        proc = subprocess.run(
            ["git", "-c", "core.quotepath=false", "status", "--porcelain", "-uall", "-z"],
            cwd=worktree_dir,
            check=False,
            capture_output=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    if not proc.stdout:
        return set()

    tokens = proc.stdout.decode("utf-8", errors="replace").split("\0")
    found: set[str] = set()
    idx = 0
    while idx < len(tokens):
        entry = tokens[idx]
        idx += 1
        if not entry or len(entry) < 4:
            continue
        status_xy = entry[:2]
        path = entry[3:]
        if path:
            found.add(path)
        if ("R" in status_xy or "C" in status_xy) and idx < len(tokens):
            orig_path = tokens[idx]
            idx += 1
            if orig_path:
                found.add(orig_path)
    return found


def _resolve_member_changed_files(
    member: dict,
    base_head: str | None = None,
    repo_cwd: str | None = None,
) -> list[str]:
    """Resolve live changed files for a member across active worktrees, auto-pruned worktree branches, or recorded deltas."""
    wt = member.get("worktreePath")
    if wt and os.path.isdir(wt):
        uncommitted = _git_uncommitted_files(wt)
        if uncommitted is not None:
            found = set(uncommitted)
            committed = _git_committed_files_since(wt, base_head, ref="HEAD")
            if committed:
                found.update(committed)
            return sorted(p for p in found if not _is_ephemeral_worktree_artifact(p, wt))

    branch = member.get("worktreeBranch")
    if branch and repo_cwd and os.path.isdir(repo_cwd):
        committed = _git_committed_files_since(repo_cwd, base_head, ref=str(branch))
        if committed is not None:
            return sorted(p for p in committed if not _is_ephemeral_worktree_artifact(p, repo_cwd))

    return sorted(
        {
            p
            for raw in (member.get("changedFiles") or [])
            for p in _expand_git_change_paths(str(raw))
            if not _is_ephemeral_worktree_artifact(p, repo_cwd)
        }
    )


def find_dirty_worktrees(members: dict, target_cwd: str) -> list[dict]:
    """Return list of member worktrees (distinct from `target_cwd`) with uncommitted files."""
    dirty: list[dict] = []
    for name, member in (members or {}).items():
        if not isinstance(member, dict):
            continue
        wt = member.get("worktreePath")
        if wt and os.path.isdir(wt) and normalize_workspace(wt) != target_cwd:
            uncommitted = _git_uncommitted_files(wt)
            if uncommitted:
                dirty.append({"member": name, "worktreePath": wt, "dirtyFiles": len(uncommitted)})
    return dirty


def cleanup_clean_worktrees(members: dict, target_cwd: str, *, force: bool = False) -> list[dict]:
    """Unlock and remove member git worktrees (distinct from `target_cwd`).

    When `force=False` (default), never removes worktrees with uncommitted changes.
    When `force=True`, removes dirty worktrees with `git worktree remove --force`.
    """
    results: list[dict] = []
    seen_paths: set[str] = set()
    for name, member in (members or {}).items():
        if not isinstance(member, dict):
            continue
        wt = member.get("worktreePath")
        if not wt or not os.path.isdir(wt):
            continue
        norm_wt = normalize_workspace(wt)
        if norm_wt == target_cwd or norm_wt in seen_paths:
            continue
        seen_paths.add(norm_wt)
        uncommitted = _git_uncommitted_files(wt)
        if uncommitted is None or (len(uncommitted) > 0 and not force):
            results.append({
                "member": name,
                "worktreePath": wt,
                "worktreeBranch": member.get("worktreeBranch"),
                "removed": False,
                "error": "worktree has uncommitted changes" if uncommitted else "not a readable git worktree",
            })
            continue
        try:
            subprocess.run(
                ["git", "worktree", "unlock", "--", wt],
                cwd=target_cwd,
                check=False,
                capture_output=True,
                timeout=10,
            )
            rm_cmd = (
                ["git", "worktree", "remove", "--force", "--", wt]
                if force
                else ["git", "worktree", "remove", "--", wt]
            )
            proc = subprocess.run(
                rm_cmd,
                cwd=target_cwd,
                check=False,
                capture_output=True,
                text=True,
                timeout=15,
            )
            if proc.returncode == 0:
                results.append({
                    "member": name,
                    "worktreePath": wt,
                    "worktreeBranch": member.get("worktreeBranch"),
                    "removed": True,
                    "error": None,
                })
            else:
                err_line = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip().splitlines()[0][:160]
                results.append({
                    "member": name,
                    "worktreePath": wt,
                    "worktreeBranch": member.get("worktreeBranch"),
                    "removed": False,
                    "error": err_line,
                })
        except (OSError, subprocess.SubprocessError) as exc:
            results.append({
                "member": name,
                "worktreePath": wt,
                "worktreeBranch": member.get("worktreeBranch"),
                "removed": False,
                "error": str(exc),
            })
    return results


def audit_team_contracts(team: dict) -> dict:
    """Evaluate protected shared files, per-member ownership, and cross-member overlaps."""
    protected = list(team.get("protectedPaths") or [])
    base_head = team.get("baseHead")
    repo_cwd = team.get("cwd")
    members_report: dict[str, dict] = {}
    protected_violations: list[dict] = []
    ownership_violations: list[dict] = []
    file_writers: dict[str, list[str]] = {}

    for name, member in (team.get("members") or {}).items():
        if not isinstance(member, dict):
            continue
        files = _resolve_member_changed_files(member, base_head=base_head, repo_cwd=repo_cwd)
        owns = list(member.get("owns") or [])
        members_report[name] = {
            "status": member.get("status"),
            "owns": owns,
            "worktreePath": member.get("worktreePath"),
            "changedFiles": files,
        }
        for path in files:
            file_writers.setdefault(path, []).append(name)
            for pat in protected:
                if _match_path_rule(path, pat):
                    protected_violations.append({"member": name, "path": path, "rule": pat})
                    break
            if owns and not any(_match_path_rule(path, pat) for pat in owns):
                ownership_violations.append({"member": name, "path": path, "owns": owns})

    overlaps = [
        {"path": path, "members": sorted(writers)}
        for path, writers in sorted(file_writers.items())
        if len(writers) > 1
    ]
    ok = not (protected_violations or ownership_violations or overlaps)
    return {
        "ok": ok,
        "protectedPaths": protected,
        "members": members_report,
        "protectedViolations": protected_violations,
        "ownershipViolations": ownership_violations,
        "overlaps": overlaps,
    }
