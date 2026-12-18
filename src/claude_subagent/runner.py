"""Core subagent execution runner for claude-subagent."""

from __future__ import annotations

import contextlib
import os
import shlex
import time
import uuid

from .configuration import format_setup_required_message
from .telemetry import extract_cache_creation_tokens


def _resolve_mcp_strictness(with_mcp: bool, strict_mcp: bool, mcp_configs: list | None, policies: dict) -> bool:
    return False if with_mcp else (True if (strict_mcp or mcp_configs) else bool(policies.get("strictMcp", True)))


def _normalize_usage(usage_obj: dict | None) -> dict[str, int]:
    if not isinstance(usage_obj, dict):
        return {"inputTokens": 0, "outputTokens": 0, "cacheReadTokens": 0, "cacheCreationTokens": 0}
    cc_camel = usage_obj.get("cacheCreationTokens")
    cache_creation = (
        max(0, int(cc_camel))
        if cc_camel is not None
        else extract_cache_creation_tokens(usage_obj)
    )
    return {
        "inputTokens": max(0, int(usage_obj.get("inputTokens") if usage_obj.get("inputTokens") is not None else (usage_obj.get("input_tokens") or 0))),
        "outputTokens": max(0, int(usage_obj.get("outputTokens") if usage_obj.get("outputTokens") is not None else (usage_obj.get("output_tokens") or 0))),
        "cacheReadTokens": max(0, int(usage_obj.get("cacheReadTokens") if usage_obj.get("cacheReadTokens") is not None else (usage_obj.get("cache_read_input_tokens") or 0))),
        "cacheCreationTokens": cache_creation,
    }


def _merge_usage(*candidates: dict | None) -> dict[str, int]:
    best = {"inputTokens": 0, "outputTokens": 0, "cacheReadTokens": 0, "cacheCreationTokens": 0}
    best_score = 0
    for cand in candidates:
        norm = _normalize_usage(cand)
        score = sum(norm.values())
        if score > best_score:
            best = norm
            best_score = score
    return best


def _resolve_session_target(
    target_cwd: str,
    resume: str | None,
    continue_session: bool,
    fork_session: bool,
) -> tuple:
    from . import cli

    entry = None
    if resume:
        entry = cli.resolve_session_entry(target_cwd, resume)
        if not entry:
            return None, None, None, None, f"Error: Could not find session '{resume}' in {target_cwd}.\n\n{cli.get_sessions_text(target_cwd)}"
    elif continue_session:
        entry = cli.resolve_session_entry(target_cwd, "latest")
    if not entry:
        return None, None, None, None, None
    return entry["session_id"], (None if fork_session else entry.get("id")), entry.get("title"), entry.get("worktree_path"), None


def execute_subagent(
    prompt: str, cwd: str | None = None, resume: str | None = None, continue_session: bool = False,
    worktree: str | None = None, model: str | None = None, provider: str | None = None, budget: float | None = None,
    timeout: int | None = None, bare: bool = False, strict_mcp: bool = False, with_mcp: bool = False,
    mcp_configs: list | None = None, chrome: bool = False, allowed_tools: str | None = None,
    disallowed_tools: str | None = None, agent: str | None = None, role: str | None = None, readonly: bool = False,
    effort: str | None = None, title: str | None = None, add_dirs: list | None = None,
    append_system_prompt: str | None = None, permission_mode: str | None = None,
    allow_unconfigured: bool = False, max_output_chars: int | None = None, raw_json: bool = False,
    json_output: bool = False, dry_run: bool = False, quiet: bool = False,
    fork_session: bool = False, fallback_model: str | None = None, json_schema: str | None = None,
    ephemeral: bool = False, extra_claude_args: list | None = None,
) -> tuple:
    """Execute Claude subagent and return (exit_code: int, output_text: str)."""
    from . import cli

    def error_result(message: str, text: str | None = None) -> tuple:
        if json_output:
            return 1, cli._dump_json({"ok": False, "status": "error", "exitCode": 1, "error": message})
        return 1, message if text is None else text

    target_cwd = cli.normalize_workspace(cwd)
    if not os.path.isdir(target_cwd):
        return error_result(f"Error: Target directory does not exist or is not a directory: {target_cwd}")

    prompt = cli.resolve_prompt_input(prompt)
    if not prompt or not prompt.strip():
        return error_result("Error: Prompt is empty.")

    eff_agent, eff_allowed_tools = cli._resolve_role_defaults(role=role, agent=agent, allowed_tools=allowed_tools, readonly=readonly)
    config = cli.load_config()
    try:
        eff_backend, eff_provider, eff_model, cfg_perm, route_source = cli.resolve_effective_route(
            config=config, cli_provider=provider, cli_model=model, agent=eff_agent, allow_unconfigured=allow_unconfigured
        )
    except RuntimeError as e:
        if str(e) == "SETUP_REQUIRED":
            env_info = cli.discover_environment()
            if json_output:
                return cli.EXIT_SETUP_REQUIRED, cli._dump_json({
                    "ok": False, "status": "setup_required", "exitCode": cli.EXIT_SETUP_REQUIRED,
                    "discovery": env_info,
                    "error": "SETUP_REQUIRED: Run `claude-subagent setup --discover` and persist a default route.",
                })
            return cli.EXIT_SETUP_REQUIRED, format_setup_required_message(env_info)
        return 1, f"Error: {e}"
    except ValueError as e:
        return error_result(str(e), f"Error: {e}")

    eff_permission_mode = permission_mode or cfg_perm or "bypassPermissions"
    eff_strict_mcp = _resolve_mcp_strictness(with_mcp, strict_mcp, mcp_configs, (config or {}).get("policies") or {})
    resolved_schema = cli.resolve_json_schema_input(json_schema) if json_schema else None

    target_session_uuid, target_numeric_id, target_title, prior_worktree_path, sess_err = _resolve_session_target(
        target_cwd, resume, continue_session, fork_session
    )
    if sess_err:
        return error_result(sess_err)

    is_new_session = not (target_session_uuid or continue_session)
    pre_session_uuid = None if (not is_new_session or ephemeral) else str(uuid.uuid4())
    output_format = "json" if raw_json else "stream-json"

    resolved_crouter = cli.find_crouter()
    try:
        cmd = cli.build_command(
            prompt=prompt, backend=eff_backend, provider=eff_provider, model=eff_model,
            resume_uuid=target_session_uuid, continue_session=continue_session, session_id=pre_session_uuid,
            worktree=worktree, budget=budget, bare=bare, strict_mcp=eff_strict_mcp,
            allowed_tools=eff_allowed_tools, disallowed_tools=disallowed_tools, agent=eff_agent,
            effort=effort, title=title, add_dirs=add_dirs, append_system_prompt=append_system_prompt,
            permission_mode=eff_permission_mode, crouter_path=resolved_crouter, output_format=output_format, chrome=chrome,
            mcp_configs=mcp_configs, fork_session=fork_session, fallback_model=fallback_model,
            json_schema=resolved_schema, no_session_persistence=ephemeral, extra_claude_args=extra_claude_args,
        )
    except ValueError as e:
        return error_result(str(e), f"Error: {e}")

    if dry_run:
        return 0, cli._dump_json({
            "cwd": target_cwd, "routeSource": route_source, "backend": eff_backend,
            "provider": eff_provider, "model": eff_model, "agent": eff_agent,
            "allowedTools": eff_allowed_tools, "permissionMode": eff_permission_mode,
            "strictMcp": eff_strict_mcp, "chrome": chrome, "ephemeral": ephemeral,
            "forkSession": fork_session, "sessionId": target_session_uuid or pre_session_uuid,
            "command": cmd, "shell": " ".join(shlex.quote(x) for x in cmd),
        })

    git_baseline = cli.capture_git_baseline(target_cwd, worktree, prior_worktree_path, head_fn=cli.get_git_head)
    active_prior_wt = git_baseline["active_prior_wt"]
    cfg_default_model = (config or {}).get("defaultRoute", {}).get("model") if not model else None
    requested_model = eff_model or cfg_default_model
    initial_model_label = requested_model or eff_provider or "default"

    pre_reg_id = None
    pre_reg_title = cli.make_title(prompt, title) if (title or not target_title) else target_title
    provisional_uuid = pre_session_uuid or target_session_uuid
    run_token = None

    if ephemeral:
        cli._emit_stderr(
            "[claude-subagent] Notice: --ephemeral skips Claude Code transcript persistence and will not be tracked by local usage tools (e.g., Vibe Usage).",
            quiet=quiet,
        )

    if not ephemeral and provisional_uuid and not fork_session:
        run_token = uuid.uuid4().hex
        try:
            pre_reg_id, pre_reg_title = cli.register_running_session(
                target_cwd, provisional_uuid, prompt, initial_model_label,
                existing_id=target_numeric_id, custom_title=title, worktree_path=active_prior_wt, run_token=run_token,
                backend=eff_backend, provider=eff_provider, requested_model=requested_model, agent=eff_agent, role=role,
            )
        except cli.SessionBusyError as error:
            return error_result(str(error))

    tracker = cli.StreamStateTracker(initial_session_id=None if fork_session else provisional_uuid)
    started_at = time.monotonic()
    sess_tag = f"#{pre_reg_id}" if pre_reg_id else ("fork" if fork_session else "ephemeral")
    cli._emit_stderr(
        f"[claude-subagent] Session {sess_tag} (\"{pre_reg_title}\") started | "
        f"route={eff_provider or eff_backend}/{initial_model_label} | cwd={target_cwd}",
        quiet=quiet,
    )

    def _on_stream_line(line: str):
        activity = tracker.consume_line(line)
        if activity:
            cli._emit_stderr(
                f"[claude-subagent {sess_tag} +{time.monotonic() - started_at:.1f}s · turn {tracker.turns}] {activity}",
                quiet=quiet,
            )

    def _on_start(pid: int):
        if pre_reg_id is not None:
            if not cli.update_session_pid(target_cwd, pre_reg_id, pid, run_token=run_token):
                cli._emit_stderr(
                    f"[claude-subagent] Warning: failed to persist PID {pid} for session #{pre_reg_id}.",
                    quiet=quiet,
                )

    finalized = False
    try:
        try:
            returncode, stdout, stderr = cli.run_subprocess_streaming(
                cmd, target_cwd, timeout=timeout,
                on_line=_on_stream_line if output_format == "stream-json" else None,
                on_start=_on_start,
            )
        except FileNotFoundError as e:
            if pre_reg_id is not None and provisional_uuid:
                launch_err = f"Launch error: {e}"
                err_info = cli.classify_error(launch_err, exit_code=1)
                cli.finalize_session(
                    target_cwd, provisional_uuid, prompt, initial_model_label,
                    status="failed", existing_id=pre_reg_id, custom_title=title,
                    worktree_path=active_prior_wt, last_activity=launch_err, run_token=run_token,
                    backend=eff_backend, provider=eff_provider, requested_model=requested_model,
                    agent=eff_agent, role=role, elapsed_sec=round(time.monotonic() - started_at, 2),
                    exit_code=1, error_category=err_info["category"], error_summary=launch_err[:240],
                    error_hint=err_info["hint"],
                )
                finalized = True
            return error_result(f"Error launching Claude subagent: {e}")

        elapsed_sec = time.monotonic() - started_at
        payload = cli.clean_output(stdout)
        worktree_path, worktree_branch, git_inspect_dir, git_summary, git_files = cli.resolve_git_outcome(
            target_cwd, worktree, git_baseline, payload
        )

        success = returncode == 0 and payload is not None and not payload.get("is_error")
        final_status = "completed" if success else ("interrupted" if returncode < 0 else "failed")
        candidate_uuid = (
            (payload.get("session_id") if payload else None)
            or tracker.session_id
            or (None if fork_session else (target_session_uuid or pre_session_uuid))
        )
        recovered = (
            cli.recover_transcript_with_worktree(
                target_cwd, candidate_uuid,
                worktree_path=git_inspect_dir if git_inspect_dir != target_cwd else None,
                recover_fn=cli.recover_session_telemetry,
            )
            if (payload is None and candidate_uuid)
            else {}
        )

        actual_model = cli.extract_actual_model(
            payload, tracker.model or recovered.get("model") or requested_model or eff_provider or "default"
        )
        last_activity = tracker.last_activity or recovered.get("last_activity")
        effective_turns = tracker.turns or recovered.get("num_turns")
        result_text = (
            (payload.get("result", "") or tracker.last_text or "")
            if payload
            else (tracker.last_text or stdout.strip() or stderr.strip())
        )

        if payload and payload.get("is_error") and payload.get("result"):
            error_blob = str(payload["result"]) + (f"\n{stderr.strip()}" if stderr and stderr.strip() else "")
        else:
            error_blob = stderr or stdout

        error_info = None
        if not success:
            timed_out = returncode == -1 and "timed out" in (stderr or "").lower()
            interrupted = returncode < 0 and not timed_out
            error_info = cli.classify_error(error_blob, exit_code=returncode, timed_out=timed_out, interrupted=interrupted)

        usage_tracking = cli.inspect_claude_transcript_usage(
            candidate_uuid,
            target_cwd,
            worktree_path=worktree_path,
            ephemeral=ephemeral,
        )
        merged_usage = _merge_usage(
            usage_tracking.get("usage"),
            tracker.usage,
            recovered.get("usage"),
            payload.get("usage") if isinstance(payload, dict) else None,
        )
        eff_exit_code = 0 if success else (returncode if returncode != 0 else 1)
        resolved_model_for_cost = requested_model if (actual_model == "<synthetic>" and requested_model) else actual_model
        raw_cost = payload.get("total_cost_usd") if isinstance(payload, dict) else None
        eff_cost = None if cli.is_free_or_local_model(actual_model=resolved_model_for_cost, provider=eff_provider) else raw_cost
        err_summary = (
            cli.truncate_error(error_blob, max_lines=3, head_lines=1).strip()[:240]
            if error_info
            else None
        )

        if fork_session:
            should_record = not ephemeral and bool(candidate_uuid and candidate_uuid != target_session_uuid)
        else:
            should_record = not ephemeral and bool(
                (payload and payload.get("session_id"))
                or tracker.session_id
                or target_session_uuid
                or recovered.get("exists")
                or pre_reg_id is not None
            )

        session_uuid = candidate_uuid if should_record else None
        if should_record and session_uuid:
            numeric_id, resolved_title = cli.finalize_session(
                target_cwd, session_uuid, prompt, actual_model,
                status=final_status, existing_id=pre_reg_id if pre_reg_id is not None else target_numeric_id,
                custom_title=title, worktree_path=worktree_path, last_activity=last_activity, run_token=run_token,
                backend=eff_backend, provider=eff_provider, requested_model=requested_model,
                agent=eff_agent, role=role, elapsed_sec=round(elapsed_sec, 2),
                exit_code=eff_exit_code,
                error_category=error_info["category"] if error_info else None,
                error_summary=err_summary,
                error_hint=error_info["hint"] if error_info else None,
                cost_usd=eff_cost,
                usage=merged_usage if any(merged_usage.values()) else None,
                transcript_path=usage_tracking.get("transcriptPath") or recovered.get("transcript_path"),
            )
            finalized = True
            persisted = cli.resolve_session_entry(target_cwd, str(numeric_id))
            if persisted and persisted.get("status") == "stopped" and (run_token is None or persisted.get("run_token") == run_token):
                final_status = "stopped"
        else:
            numeric_id, resolved_title = None, cli.make_title(prompt, title) if title else (target_title or "Ephemeral")

        cli._emit_stderr(
            f"[claude-subagent] Session {f'#{numeric_id}' if numeric_id else 'ephemeral'} finished: {final_status} ({elapsed_sec:.1f}s)",
            quiet=quiet,
        )
        if raw_json:
            return (0 if returncode == 0 else 1), (cli._dump_json(payload) if payload else stdout)

        rendered = cli.render_run_output(
            {
                "success": success,
                "final_status": final_status,
                "numeric_id": numeric_id,
                "session_uuid": session_uuid,
                "display_title": resolved_title or target_title or "",
                "target_cwd": target_cwd,
                "worktree_path": worktree_path,
                "worktree_branch": worktree_branch,
                "route_source": route_source,
                "eff_backend": eff_backend,
                "eff_provider": eff_provider,
                "requested_model": requested_model,
                "actual_model": actual_model,
                "eff_strict_mcp": eff_strict_mcp,
                "chrome": chrome,
                "elapsed_sec": elapsed_sec,
                "payload": payload,
                "effective_turns": effective_turns,
                "git_summary": git_summary,
                "git_files": git_files,
                "result_text": result_text,
                "max_output_chars": max_output_chars,
                "last_activity": last_activity,
                "error_blob": error_blob,
                "error_info": error_info,
                "usage": merged_usage,
                "metrics": {"usage": merged_usage},
                "usage_tracking": usage_tracking,
            },
            json_output=json_output,
        )
        return (0 if success else 1), rendered
    finally:
        if not finalized and pre_reg_id is not None and provisional_uuid:
            with contextlib.suppress(OSError, ValueError):
                partial_usage = _normalize_usage(tracker.usage) if any(tracker.usage.values()) else None
                cli.finalize_session(
                    target_cwd, provisional_uuid, prompt, tracker.model or initial_model_label,
                    status="interrupted", existing_id=pre_reg_id, custom_title=title,
                    worktree_path=active_prior_wt, last_activity=tracker.last_activity, run_token=run_token,
                    backend=eff_backend, provider=eff_provider, requested_model=requested_model,
                    agent=eff_agent, role=role, elapsed_sec=round(time.monotonic() - started_at, 2),
                    exit_code=-1, error_category="interrupted", error_hint="Run was interrupted; resume or retry.",
                    usage=partial_usage,
                )
