"""Team diff inspection and serial worktree branch merge workflows."""
from __future__ import annotations

import contextlib
import os
import subprocess

from .file_storage import normalize_workspace
from .git_inspection import get_git_head
from .team_audit import (
    _git_uncommitted_files,
    _is_ephemeral_worktree_artifact,
    _resolve_member_changed_files,
    audit_team_contracts,
    cleanup_clean_worktrees,
)
from .team_store import _update_team, _utc_now, post_board_message

_VALID_STRATEGIES = ("merge", "squash", "ff-only")
_MAX_UNTRACKED_FILE_BYTES = 64 * 1024
_MAX_TOTAL_UNTRACKED_DIFF_CHARS = 256 * 1024


def _run_git_bytes(cwd: str, args: list[str], *, timeout: int = 15) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=False,
        capture_output=True,
        timeout=timeout,
    )


def _run_git_text(cwd: str, args: list[str], *, timeout: int = 15) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def _is_safe_git_ref(ref: str | None) -> bool:
    """Reject empty, whitespace/control-containing, or leading-dash refs that could be parsed as git flags."""
    if not ref or not isinstance(ref, str):
        return False
    return not (ref.startswith("-") or any(ch.isspace() or ord(ch) < 32 for ch in ref))


def _git_ref_resolves(cwd: str, ref: str) -> bool:
    if not _is_safe_git_ref(ref):
        return False
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        proc = _run_git_text(cwd, ["rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"], timeout=5)
        return proc.returncode == 0
    return False


def _list_untracked_files(worktree_dir: str) -> list[str]:
    try:
        proc = _run_git_bytes(worktree_dir, ["-c", "core.quotepath=false", "status", "--porcelain", "-uall", "-z"], timeout=5)
    except (OSError, subprocess.SubprocessError):
        return []
    if proc.returncode != 0 or not proc.stdout:
        return []
    tokens = proc.stdout.decode("utf-8", errors="replace").split("\0")
    found: list[str] = []
    idx = 0
    while idx < len(tokens):
        entry = tokens[idx]
        idx += 1
        if not entry or len(entry) < 4:
            continue
        status_xy = entry[:2]
        path = entry[3:]
        if status_xy == "??" and path and not _is_ephemeral_worktree_artifact(path, worktree_dir):
            found.append(path)
        if ("R" in status_xy or "C" in status_xy) and idx < len(tokens):
            idx += 1
    return sorted(set(found))


def _untracked_preview(worktree_dir: str, rel_path: str, remaining_budget: int) -> tuple[str, int]:
    if remaining_budget <= 0:
        return "", 0
    abs_path = os.path.join(worktree_dir, rel_path)
    if not os.path.isfile(abs_path) or os.path.islink(abs_path):
        return "", 0
    try:
        size = os.path.getsize(abs_path)
    except OSError:
        return "", 0
    if size > _MAX_UNTRACKED_FILE_BYTES:
        snippet = f"--- /dev/null\n+++ b/{rel_path}\n(untracked file skipped: {size} bytes exceeds preview cap)\n"
        clipped = snippet[:remaining_budget]
        return clipped, len(clipped)
    try:
        proc = _run_git_text(
            worktree_dir,
            ["-c", "core.quotepath=false", "diff", "--no-index", "--", os.devnull, rel_path],
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return "", 0
    raw = proc.stdout or ""
    if "Binary files " in raw:
        snippet = f"--- /dev/null\n+++ b/{rel_path}\n(binary untracked file)\n"
        clipped = snippet[:remaining_budget]
        return clipped, len(clipped)
    lines = raw.splitlines()
    normalized: list[str] = []
    for line in lines:
        if line.startswith("--- "):
            normalized.append("--- /dev/null")
        elif line.startswith("+++ "):
            normalized.append(f"+++ b/{rel_path}")
        else:
            normalized.append(line)
    snippet = "\n".join(normalized) + ("\n" if normalized else "")
    if len(snippet) > remaining_budget:
        snippet = snippet[:remaining_budget] + "\n... (truncated)\n"
    return snippet, len(snippet)


def collect_team_diffs(team: dict, member_name: str | None = None, *, stat_only: bool = False) -> dict:
    """Collect diff stats and unified previews for one or all team members."""
    members_map = team.get("members") or {}
    if member_name is not None:
        if member_name not in members_map:
            raise KeyError(f"Member '{member_name}' not found in team '{team.get('name', '')}'.")
        selected = [(member_name, members_map[member_name])]
    else:
        selected = [(k, members_map[k]) for k in sorted(members_map.keys()) if isinstance(members_map[k], dict)]

    base_head = team.get("baseHead")
    repo_cwd = team.get("cwd") or os.getcwd()
    entries: list[dict] = []

    for name, member in selected:
        if not isinstance(member, dict):
            continue
        wt_path = member.get("worktreePath")
        wt_branch = member.get("worktreeBranch")
        has_wt = bool(wt_path and os.path.isdir(wt_path))

        uncommitted_set = _git_uncommitted_files(wt_path) if has_wt else None
        uncommitted_files = sorted(uncommitted_set) if uncommitted_set is not None else []
        untracked_files = _list_untracked_files(wt_path) if has_wt else []
        changed_files = _resolve_member_changed_files(member, base_head=base_head, repo_cwd=repo_cwd)

        stat_text = ""
        diff_text = ""
        if has_wt:
            diff_ref = base_head if (base_head and _git_ref_resolves(wt_path, base_head)) else "HEAD"
            stat_proc = _run_git_text(wt_path, ["-c", "core.quotepath=false", "diff", "--stat", diff_ref], timeout=10)
            stat_text = (stat_proc.stdout or "").strip("\n")
            if not stat_only:
                diff_proc = _run_git_text(wt_path, ["-c", "core.quotepath=false", "diff", diff_ref], timeout=10)
                diff_parts: list[str] = []
                if diff_proc.stdout:
                    diff_parts.append(diff_proc.stdout)
                budget = _MAX_TOTAL_UNTRACKED_DIFF_CHARS
                for rel in untracked_files:
                    snippet, used = _untracked_preview(wt_path, rel, budget)
                    if snippet:
                        diff_parts.append(snippet)
                        budget -= used
                    if budget <= 0:
                        break
                diff_text = "".join(diff_parts)
        elif wt_branch and repo_cwd and os.path.isdir(repo_cwd):
            if base_head and _git_ref_resolves(repo_cwd, base_head) and _git_ref_resolves(repo_cwd, str(wt_branch)):
                rng = f"{base_head}..{wt_branch}"
                stat_proc = _run_git_text(repo_cwd, ["-c", "core.quotepath=false", "diff", "--stat", rng], timeout=10)
                stat_text = (stat_proc.stdout or "").strip("\n")
                if not stat_only:
                    diff_proc = _run_git_text(repo_cwd, ["-c", "core.quotepath=false", "diff", rng], timeout=10)
                    diff_text = diff_proc.stdout or ""
        else:
            if base_head and changed_files and os.path.isdir(repo_cwd) and _git_ref_resolves(repo_cwd, base_head):
                stat_proc = _run_git_text(
                    repo_cwd,
                    ["-c", "core.quotepath=false", "diff", "--stat", base_head, "--", *changed_files],
                    timeout=10,
                )
                stat_text = (stat_proc.stdout or "").strip("\n")
                if not stat_only:
                    diff_proc = _run_git_text(
                        repo_cwd,
                        ["-c", "core.quotepath=false", "diff", base_head, "--", *changed_files],
                        timeout=10,
                    )
                    diff_text = diff_proc.stdout or ""

        entries.append({
            "member": name,
            "status": member.get("status"),
            "worktreeBranch": wt_branch,
            "worktreePath": wt_path,
            "changedFiles": changed_files,
            "uncommittedFiles": uncommitted_files,
            "untrackedFiles": untracked_files,
            "stat": stat_text,
            "diff": diff_text,
        })

    return {"ok": True, "baseHead": base_head, "members": entries}


def _dry_run_branch(target_cwd: str, branch: str, *, strategy: str = "merge") -> dict:
    if not _is_safe_git_ref(branch):
        return {"member_branch": branch, "alreadyMerged": False, "canMerge": False, "conflicts": [], "note": "invalid branch ref"}
    anc = _run_git_text(target_cwd, ["merge-base", "--is-ancestor", branch, "HEAD"], timeout=10)
    if anc.returncode == 0:
        return {"member_branch": branch, "alreadyMerged": True, "canMerge": True, "conflicts": []}
    if strategy == "ff-only":
        ff_check = _run_git_text(target_cwd, ["merge-base", "--is-ancestor", "HEAD", branch], timeout=10)
        if ff_check.returncode != 0:
            return {
                "member_branch": branch,
                "alreadyMerged": False,
                "canMerge": False,
                "conflicts": [],
                "note": "branch diverged from HEAD; cannot fast-forward",
            }
        return {"member_branch": branch, "alreadyMerged": False, "canMerge": True, "conflicts": []}
    probe = _run_git_text(target_cwd, ["merge-tree", "--write-tree", "--name-only", "HEAD", branch], timeout=15)
    if probe.returncode == 0:
        return {"member_branch": branch, "alreadyMerged": False, "canMerge": True, "conflicts": []}
    if probe.returncode == 1:
        # Format with `--write-tree --name-only`:
        # line 0: <tree-oid>
        # lines 1..k (until blank line): conflicting file paths
        # lines after blank line: informational CONFLICT messages
        lines = (probe.stdout or "").splitlines()
        conflicts: list[str] = []
        for raw_line in lines[1:]:
            stripped = raw_line.strip()
            if not stripped:
                break
            if "\t" in raw_line:
                path_part = raw_line.split("\t", 1)[1].strip()
                if path_part:
                    conflicts.append(path_part)
            elif not stripped.startswith(("CONFLICT", "Auto-merging", "Merge made")):
                conflicts.append(stripped)
        conflicts = sorted(set(conflicts))
        if not conflicts:
            conflicts = [line.strip() for line in lines if "CONFLICT" in line]
        return {"member_branch": branch, "alreadyMerged": False, "canMerge": False, "conflicts": conflicts}
    # Older git without --write-tree: fall back to merge-base check only.
    return {
        "member_branch": branch,
        "alreadyMerged": False,
        "canMerge": None,
        "conflicts": [],
        "note": (probe.stderr or probe.stdout or "merge-tree unsupported").strip()[:160],
    }


def _abort_merge_if_needed(target_cwd: str) -> None:
    merge_head = os.path.join(target_cwd, ".git", "MERGE_HEAD")
    git_dir_proc = _run_git_text(target_cwd, ["rev-parse", "--git-dir"], timeout=5)
    if git_dir_proc.returncode == 0 and git_dir_proc.stdout.strip():
        gdir = git_dir_proc.stdout.strip()
        if not os.path.isabs(gdir):
            gdir = os.path.join(target_cwd, gdir)
        merge_head = os.path.join(gdir, "MERGE_HEAD")
    if os.path.exists(merge_head):
        _run_git_text(target_cwd, ["merge", "--abort"], timeout=10)
    else:
        _run_git_text(target_cwd, ["reset", "--merge"], timeout=10)


def _record_member_merged(
    team_dir: str,
    member_name: str,
    merge_commit: str | None,
    *,
    strategy: str | None = None,
) -> None:
    now = _utc_now()

    def _mut(data: dict):
        m = (data.get("members") or {}).get(member_name)
        if isinstance(m, dict):
            m["merged"] = True
            if merge_commit:
                m["mergeCommit"] = merge_commit
            if strategy:
                m["mergeStrategy"] = strategy
            m.setdefault("mergedAt", now)
        return data

    _update_team(team_dir, _mut)


def _auto_commit_worktree(wt_path: str, team_slug: str, member_name: str) -> tuple[bool, str | None, str | None]:
    """Stage and commit uncommitted changes inside a member worktree (excluding `.claude/worktrees`)."""
    add_proc = _run_git_text(wt_path, ["add", "-A", "--", ".", ":(exclude).claude/worktrees"], timeout=15)
    if add_proc.returncode != 0:
        add_proc = _run_git_text(wt_path, ["add", "-A"], timeout=15)
    if add_proc.returncode != 0:
        err = (add_proc.stderr or add_proc.stdout or f"git add exit {add_proc.returncode}").strip()[:200]
        return False, None, err
    staged_check = _run_git_text(wt_path, ["diff", "--cached", "--quiet"], timeout=10)
    if staged_check.returncode == 0:
        return True, get_git_head(wt_path), None
    msg = f"chore(team): commit {team_slug}/{member_name} worktree changes"
    commit_proc = _run_git_text(wt_path, ["commit", "-m", msg], timeout=20)
    if commit_proc.returncode != 0:
        err = (commit_proc.stderr or commit_proc.stdout or f"git commit exit {commit_proc.returncode}").strip()[:200]
        return False, None, err
    return True, get_git_head(wt_path), None


def merge_team_members(
    team: dict,
    team_dir: str,
    member_name: str | None = None,
    *,
    strategy: str = "merge",
    dry_run: bool = False,
    cleanup: bool = False,
    skip_check: bool = False,
    auto_commit: bool = False,
) -> tuple[bool, dict]:
    """Safely dry-run or serially merge team member branches into coordinator HEAD."""
    if strategy not in _VALID_STRATEGIES:
        return False, {"ok": False, "error": f"Invalid merge strategy '{strategy}'. Expected one of: {', '.join(_VALID_STRATEGIES)}."}

    target_cwd = normalize_workspace(team.get("cwd") or os.getcwd())
    team_slug = team.get("slug") or team.get("name") or "team"
    members_map = team.get("members") or {}

    # 1. Coordinator working tree must be clean (ignoring Claude Code's `.claude/worktrees/`).
    raw_coord_dirty = _git_uncommitted_files(target_cwd)
    if raw_coord_dirty is None:
        return False, {"ok": False, "error": f"Coordinator directory is not a readable git work tree: {target_cwd}"}
    coord_dirty = {p for p in raw_coord_dirty if not _is_ephemeral_worktree_artifact(p, target_cwd)}
    if coord_dirty:
        return False, {
            "ok": False,
            "error": f"Coordinator working tree has uncommitted changes ({len(coord_dirty)} file(s)). Commit or stash before merging.",
            "dirtyFiles": sorted(coord_dirty),
        }

    # 2. Contract audit gate.
    audit = None
    if not skip_check:
        audit = audit_team_contracts(team)
        if not audit.get("ok"):
            return False, {
                "ok": False,
                "error": "Team contract audit failed (ownership/protected/overlap violations). Fix or pass --skip-check.",
                "audit": audit,
            }

    # 3. Select target members.
    if member_name is not None:
        if member_name not in members_map:
            return False, {"ok": False, "error": f"Member '{member_name}' not found in team '{team_slug}'."}
        m = members_map[member_name]
        if not isinstance(m, dict) or not m.get("worktreeBranch"):
            return False, {"ok": False, "error": f"Member '{member_name}' has no worktreeBranch to merge."}
        targets = [(member_name, m)]
    else:
        targets = [
            (k, members_map[k])
            for k in sorted(members_map.keys())
            if isinstance(members_map[k], dict)
            and members_map[k].get("worktreeBranch")
            and not members_map[k].get("readonly")
        ]
        if not targets:
            return False, {"ok": False, "error": f"No mergeable worktree branches found in team '{team_slug}'."}

    # 4. Refuse running members.
    running = [name for name, m in targets if m.get("status") == "running"]
    if running:
        return False, {"ok": False, "error": f"Cannot merge while member(s) are still running: {', '.join(running)}."}

    # 5. Inspect dirty member worktrees (ignoring ephemeral `.claude/worktrees/` artifacts).
    dirty_members: list[dict] = []
    dirty_by_member: dict[str, dict] = {}
    for name, m in targets:
        wt = m.get("worktreePath")
        if wt and os.path.isdir(wt) and normalize_workspace(wt) != target_cwd:
            raw_wt_dirty = _git_uncommitted_files(wt)
            wt_dirty = {p for p in (raw_wt_dirty or set()) if not _is_ephemeral_worktree_artifact(p, wt)}
            if wt_dirty:
                entry = {"member": name, "worktreePath": wt, "dirtyFiles": sorted(wt_dirty)}
                dirty_members.append(entry)
                dirty_by_member[name] = entry
    if dirty_members and not auto_commit:
        return False, {
            "ok": False,
            "error": "Refusing to merge member worktree(s) with uncommitted changes: "
            + ", ".join(f"{d['member']} ({len(d['dirtyFiles'])} file(s))" for d in dirty_members)
            + ". Commit them first or pass --auto-commit.",
            "dirtyMembers": dirty_members,
        }

    # 6. Verify each target branch is safe and resolves.
    for name, m in targets:
        branch = str(m.get("worktreeBranch") or "")
        if not _is_safe_git_ref(branch):
            return False, {"ok": False, "error": f"Invalid branch ref '{branch}' for member '{name}'."}
        if not _git_ref_resolves(target_cwd, branch):
            return False, {"ok": False, "error": f"Branch '{branch}' for member '{name}' does not resolve in {target_cwd}."}

    if dry_run:
        dry_results = []
        all_ok = True
        for name, m in targets:
            branch = str(m["worktreeBranch"])
            info = _dry_run_branch(target_cwd, branch, strategy=strategy)
            row = {"member": name, "branch": branch, **info}
            if auto_commit and name in dirty_by_member:
                row["wouldAutoCommit"] = True
                row["dirtyFiles"] = dirty_by_member[name]["dirtyFiles"]
                if row.get("alreadyMerged"):
                    row["alreadyMerged"] = False
                    row["note"] = "uncommitted worktree changes will be auto-committed before merge"
            if row.get("canMerge") is False:
                all_ok = False
            dry_results.append(row)
        return all_ok, {
            "ok": all_ok,
            "dryRun": True,
            "strategy": strategy,
            "results": dry_results,
        }

    # Real serial merge (per-member audited auto-commit runs right before merging that member
    # so a failure on an earlier member never mutates later members' worktrees).
    results: list[dict] = []
    for name, m in targets:
        branch = str(m["worktreeBranch"])
        member_ac_sha: str | None = None
        if auto_commit and name in dirty_by_member:
            ok_ac, sha, ac_err = _auto_commit_worktree(dirty_by_member[name]["worktreePath"], team_slug, name)
            if not ok_ac:
                return False, {
                    "ok": False,
                    "strategy": strategy,
                    "failedMember": name,
                    "results": results,
                    "error": f"Auto-commit failed for member '{name}': {ac_err}",
                }
            member_ac_sha = sha

        anc = _run_git_text(target_cwd, ["merge-base", "--is-ancestor", branch, "HEAD"], timeout=10)
        if anc.returncode == 0:
            head_now = get_git_head(target_cwd)
            if not m.get("merged"):
                _record_member_merged(team_dir, name, m.get("mergeCommit") or head_now)
            row = {
                "member": name,
                "branch": branch,
                "action": "already-merged",
                "mergeCommit": m.get("mergeCommit") or head_now,
            }
            if member_ac_sha is not None:
                row["autoCommitted"] = True
                row["autoCommitSha"] = member_ac_sha
            results.append(row)
            continue

        if strategy == "merge":
            msg = f"Merge team {team_slug}/{name} ({branch})"
            proc = _run_git_text(target_cwd, ["merge", "--no-ff", "-m", msg, branch], timeout=30)
        elif strategy == "squash":
            proc = _run_git_text(target_cwd, ["merge", "--squash", branch], timeout=30)
            if proc.returncode == 0:
                staged_check = _run_git_text(target_cwd, ["diff", "--cached", "--quiet"], timeout=10)
                if staged_check.returncode == 0:
                    head_now = get_git_head(target_cwd)
                    if not m.get("merged"):
                        _record_member_merged(team_dir, name, m.get("mergeCommit") or head_now, strategy="squash")
                    row = {
                        "member": name,
                        "branch": branch,
                        "action": "already-merged",
                        "mergeCommit": m.get("mergeCommit") or head_now,
                    }
                    if member_ac_sha is not None:
                        row["autoCommitted"] = True
                        row["autoCommitSha"] = member_ac_sha
                    results.append(row)
                    continue
                msg = f"Squash team {team_slug}/{name} ({branch})"
                proc = _run_git_text(target_cwd, ["commit", "-m", msg], timeout=30)
        else:  # ff-only
            proc = _run_git_text(target_cwd, ["merge", "--ff-only", branch], timeout=30)

        if proc.returncode != 0:
            conflict_proc = _run_git_text(target_cwd, ["diff", "--name-only", "--diff-filter=U"], timeout=10)
            conflicts = [line.strip() for line in (conflict_proc.stdout or "").splitlines() if line.strip()]
            _abort_merge_if_needed(target_cwd)
            fail_row = {
                "member": name,
                "branch": branch,
                "action": "conflict",
                "conflicts": conflicts,
                "error": (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()[:240],
            }
            if member_ac_sha is not None:
                fail_row["autoCommitted"] = True
                fail_row["autoCommitSha"] = member_ac_sha
            results.append(fail_row)
            with contextlib.suppress(Exception):
                post_board_message(team_dir, "coordinator", f"Merge conflict for @{name} ({branch}); aborted cleanly.")
            return False, {
                "ok": False,
                "strategy": strategy,
                "failedMember": name,
                "conflicts": conflicts,
                "results": results,
                "error": f"Merge failed for member '{name}' ({branch}); aborted cleanly.",
            }

        merge_commit = get_git_head(target_cwd)
        _record_member_merged(team_dir, name, merge_commit, strategy=strategy)
        with contextlib.suppress(Exception):
            post_board_message(team_dir, "coordinator", f"Merged @{name} ({branch}) via {strategy} -> {(merge_commit or '')[:12]}.")
        row = {
            "member": name,
            "branch": branch,
            "action": strategy,
            "mergeCommit": merge_commit,
        }
        if member_ac_sha is not None:
            row["autoCommitted"] = True
            row["autoCommitSha"] = member_ac_sha
        results.append(row)

    cleanup_report: dict | None = None
    if cleanup:
        selected_map = {name: members_map[name] for name, _ in targets if name in members_map}
        cleaned_wts = cleanup_clean_worktrees(selected_map, target_cwd)
        deleted_branches: list[dict] = []
        result_by_member = {r["member"]: r for r in results}
        for name, m in targets:
            branch = str(m.get("worktreeBranch") or "")
            if not branch:
                continue
            was_squash = strategy == "squash" or m.get("mergeStrategy") == "squash" or (
                result_by_member.get(name, {}).get("action") == "squash"
            )
            flag = "-D" if was_squash else "-d"
            bproc = _run_git_text(target_cwd, ["branch", flag, "--", branch], timeout=10)
            deleted_branches.append({
                "member": name,
                "branch": branch,
                "deleted": bproc.returncode == 0,
                "error": None if bproc.returncode == 0 else (bproc.stderr or bproc.stdout or "").strip()[:160],
            })
        cleanup_report = {"worktrees": cleaned_wts, "branches": deleted_branches}

    payload = {"ok": True, "strategy": strategy, "results": results}
    if cleanup_report is not None:
        payload["cleanup"] = cleanup_report
    return True, payload
