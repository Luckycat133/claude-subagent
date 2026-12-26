"""Core subagent execution runner for claude-subagent."""

from __future__ import annotations

import contextlib
import os
import shlex
import time
import uuid

from .configuration import format_setup_required_message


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
            return None, None, None, None, None, f"Error: Could not find session '{resume}' in {target_cwd}.\n\n{cli.get_sessions_text(target_cwd)}"
    elif continue_session:
        entry = cli.resolve_session_entry(target_cwd, "latest")
    if not entry:
        return None, None, None, None, None, None
    raw_model = entry.get("model")
    prior_model = raw_model.strip() if (isinstance(raw_model, str) and raw_model.strip() and raw_model != "<synthetic>") else None
    return entry["session_id"], (None if fork_session else entry.get("id")), entry.get("title"), entry.get("worktree_path"), prior_model, None


def _merge_default_claude_args(
    saved_args: list | None,
    extra_claude_args: list | None,
    *,
    chrome: bool | None = None,
    effort: str | None = None,
    with_mcp: bool = False,
) -> list:
    from . import cli

    tokens = [x for x in saved_args if isinstance(x, str) and x.strip()] if isinstance(saved_args, (list, tuple)) else []
    extra = list(extra_claude_args or [])

    strip_chrome = chrome is not None or cli._has_claude_flag(extra, "--chrome", "--no-chrome")
    strip_effort = bool(effort) or cli._has_claude_flag(extra, "--effort")
    strip_strict_mcp = bool(with_mcp)

    filtered = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if strip_chrome and (
            tok in ("--chrome", "--no-chrome")
            or tok.startswith(("--chrome=", "--no-chrome="))
        ):
            i += 1
            continue
        if strip_effort:
            if tok == "--effort":
                i += 2 if (i + 1 < len(tokens) and not tokens[i + 1].startswith("-")) else 1
                continue
            if tok.startswith("--effort="):
                i += 1
                continue
        if strip_strict_mcp and (tok == "--strict-mcp-config" or tok.startswith("--strict-mcp-config=")):
            i += 1
            continue
        filtered.append(tok)
        i += 1

    return filtered + extra


def execute_subagent(
    prompt: str, cwd: str | None = None, resume: str | None = None, continue_session: bool = False,
    worktree: str | None = None, model: str | None = None, provider: str | None = None, budget: float | None = None,
    timeout: int | None = None, bare: bool = False, strict_mcp: bool = False, with_mcp: bool = False,
    mcp_configs: list | None = None, chrome: bool | None = None, allowed_tools: str | None = None,
    disallowed_tools: str | None = None, agent: str | None = None, agents: str | None = None,
    forward_subagent_text: bool = False, role: str | None = None, readonly: bool = False,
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
    resolved_crouter = cli.find_crouter()
    try:
        eff_backend, eff_provider, eff_model, cfg_perm, route_source = cli.resolve_effective_route(
            config=config, cli_provider=provider, cli_model=model, agent=eff_agent,
            allow_unconfigured=allow_unconfigured, crouter_path=resolved_crouter,
        )
    except RuntimeError as e:
        if str(e) == "SETUP_REQUIRED":
            env_info = cli.discover_environment(crouter_path=resolved_crouter)
            if json_output:
                return cli.EXIT_SETUP_REQUIRED, cli._dump_json({
                    "ok": False, "status": "setup_required", "exitCode": cli.EXIT_SETUP_REQUIRED,
                    "discovery": env_info,
                    "error": "SETUP_REQUIRED: Run `claude-subagent setup --discover` and persist a default route.",
                })
            return cli.EXIT_SETUP_REQUIRED, format_setup_required_message(env_info)
        return error_result(str(e), f"Error: {e}")
    except ValueError as e:
        return error_result(str(e), f"Error: {e}")

    saved_claude_args = ((config or {}).get("policies") or {}).get("claudeArgs")
    merged_extra_claude_args = _merge_default_claude_args(
        saved_claude_args,
        extra_claude_args,
        chrome=chrome,
        effort=effort,
        with_mcp=with_mcp,
    )

    has_agent = bool(eff_agent) or cli._has_claude_flag(merged_extra_claude_args, "--agent")
    if eff_backend == "crouter" and has_agent and not cli._has_claude_flag(merged_extra_claude_args, "--model"):
        eff_model = cli.resolve_crouter_model(eff_provider, eff_model, crouter_path=resolved_crouter) or eff_model

    eff_permission_mode = permission_mode or cfg_perm or "bypassPermissions"
    eff_strict_mcp = False if with_mcp else (
        bool(strict_mcp or mcp_configs) or cli._has_claude_flag(merged_extra_claude_args, "--strict-mcp-config")
    )
    eff_chrome = chrome
    if eff_chrome is None:
        if cli._has_claude_flag(merged_extra_claude_args, "--chrome"):
            eff_chrome = True
        elif cli._has_claude_flag(merged_extra_claude_args, "--no-chrome"):
            eff_chrome = False
    eff_effort = effort
    try:
        resolved_agents = cli.resolve_agents_input(agents) if agents else None
    except (ValueError, TypeError) as e:
        return error_result(str(e), f"Error: {e}")
    resolved_schema = cli.resolve_json_schema_input(json_schema) if json_schema else None

    target_session_uuid, target_numeric_id, target_title, prior_worktree_path, prior_model, sess_err = _resolve_session_target(
        target_cwd, resume, continue_session, fork_session
    )
    if sess_err:
        return error_result(sess_err)

    is_new_session = not (target_session_uuid or continue_session)
    pre_session_uuid = None if (not is_new_session or ephemeral) else str(uuid.uuid4())
    output_format = "json" if raw_json else "stream-json"

    try:
        cmd = cli.build_command(
            prompt=prompt, backend=eff_backend, provider=eff_provider, model=eff_model,
            resume_uuid=target_session_uuid, continue_session=continue_session, session_id=pre_session_uuid,
            worktree=worktree, budget=budget, bare=bare, strict_mcp=eff_strict_mcp,
            allowed_tools=eff_allowed_tools, disallowed_tools=disallowed_tools, agent=eff_agent,
            agents=resolved_agents, forward_subagent_text=forward_subagent_text,
            effort=eff_effort, title=title, add_dirs=add_dirs, append_system_prompt=append_system_prompt,
            permission_mode=eff_permission_mode, crouter_path=resolved_crouter, output_format=output_format, chrome=eff_chrome,
            mcp_configs=mcp_configs, fork_session=fork_session, fallback_model=fallback_model,
            json_schema=resolved_schema, no_session_persistence=ephemeral, extra_claude_args=merged_extra_claude_args,
        )
    except ValueError as e:
        return error_result(str(e), f"Error: {e}")

    if dry_run:
        return 0, cli._dump_json({
            "cwd": target_cwd, "routeSource": route_source, "backend": eff_backend,
            "provider": eff_provider, "model": eff_model, "agent": eff_agent,
            "agents": resolved_agents,
            "forwardSubagentText": bool(output_format == "stream-json" and (forward_subagent_text or resolved_agents)),
            "allowedTools": eff_allowed_tools, "permissionMode": eff_permission_mode,
            "strictMcp": eff_strict_mcp, "chrome": eff_chrome, "effort": eff_effort, "ephemeral": ephemeral,
            "forkSession": fork_session, "sessionId": target_session_uuid or pre_session_uuid,
            "claudeArgs": merged_extra_claude_args,
            "command": cmd, "shell": " ".join(shlex.quote(x) for x in cmd),
        })

    git_baseline = cli.capture_git_baseline(target_cwd, worktree, prior_worktree_path, head_fn=cli.get_git_head)
    active_prior_wt = git_baseline["active_prior_wt"]
    requested_model = eff_model
    initial_model_label = requested_model or prior_model or eff_provider or "default"

    pre_reg_id = None
    pre_reg_title = cli.make_title(prompt, title) if (title or not target_title) else target_title
    provisional_uuid = pre_session_uuid or target_session_uuid
    run_token = None

    if not ephemeral and provisional_uuid and not fork_session:
        run_token = uuid.uuid4().hex
        try:
            pre_reg_id, pre_reg_title = cli.register_running_session(
                target_cwd, provisional_uuid, prompt, initial_model_label,
                existing_id=target_numeric_id, custom_title=title, worktree_path=active_prior_wt,
                run_token=run_token, requested_model=requested_model,
            )
        except cli.SessionBusyError as error:
            return error_result(str(error))

    tracker = cli.StreamStateTracker(initial_session_id=None if fork_session else provisional_uuid)
    started_at = time.monotonic()
    sess_tag = f"#{pre_reg_id}" if pre_reg_id else ("fork" if fork_session else "ephemeral")
    cli._emit_stderr(
        f'[claude-subagent] "{pre_reg_title}" started ({sess_tag}) | '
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
        if pre_reg_id is not None and not cli.update_session_pid(target_cwd, pre_reg_id, pid, run_token=run_token):
            cli._emit_stderr(f"[claude-subagent] Warning: failed to persist PID {pid} for session #{pre_reg_id}.", quiet=quiet)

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
                cli.finalize_session(
                    target_cwd, provisional_uuid, prompt, initial_model_label,
                    status="failed", existing_id=pre_reg_id, custom_title=title,
                    worktree_path=active_prior_wt, last_activity=f"Launch error: {e}",
                    run_token=run_token, requested_model=requested_model,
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
            cli.recover_session_telemetry(
                target_cwd, candidate_uuid,
                worktree_path=git_inspect_dir if git_inspect_dir != target_cwd else None,
            )
            if (payload is None and candidate_uuid)
            else {}
        )

        actual_model = cli.extract_actual_model(
            payload, tracker.model or recovered.get("model") or requested_model or prior_model or eff_provider or "default"
        )
        last_activity = tracker.last_activity or recovered.get("last_activity")
        effective_turns = tracker.turns or recovered.get("num_turns")
        result_text = (
            (payload.get("result", "") or tracker.last_text or "")
            if payload
            else (tracker.last_text or stdout.strip() or stderr.strip())
        )

        if returncode == 0 and payload is None:
            error_blob = "Claude exited without a final result." + (f"\n{stderr.strip()}" if stderr and stderr.strip() else "")
        elif payload and payload.get("is_error") and payload.get("result"):
            error_blob = str(payload["result"]) + (f"\n{stderr.strip()}" if stderr and stderr.strip() else "")
        else:
            error_blob = stderr or stdout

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
                custom_title=title, worktree_path=worktree_path, last_activity=last_activity,
                run_token=run_token, requested_model=requested_model,
            )
            finalized = True
            persisted = cli.resolve_session_entry(target_cwd, str(numeric_id))
            if persisted and persisted.get("status") == "stopped" and (run_token is None or persisted.get("run_token") == run_token):
                final_status = "stopped"
        else:
            numeric_id, resolved_title = None, cli.make_title(prompt, title) if title else (target_title or "Ephemeral")

        finish_label = resolved_title or target_title or (f"Session #{numeric_id}" if numeric_id else "ephemeral")
        cli._emit_stderr(
            f'[claude-subagent] "{finish_label}" finished: {final_status} ({elapsed_sec:.1f}s)',
            quiet=quiet,
        )
        if raw_json:
            return (0 if success else 1), (cli._dump_json(payload) if payload else stdout)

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
                "prior_model": prior_model,
                "actual_model": actual_model,
                "eff_strict_mcp": eff_strict_mcp,
                "chrome": eff_chrome,
                "effort": eff_effort,
                "elapsed_sec": elapsed_sec,
                "payload": payload,
                "effective_turns": effective_turns,
                "git_summary": git_summary,
                "git_files": git_files,
                "result_text": result_text,
                "max_output_chars": max_output_chars,
                "last_activity": last_activity,
                "error_blob": error_blob,
            },
            json_output=json_output,
        )
        return (0 if success else 1), rendered
    finally:
        if not finalized and pre_reg_id is not None and provisional_uuid:
            with contextlib.suppress(OSError, ValueError):
                cli.finalize_session(
                    target_cwd, provisional_uuid, prompt, tracker.model or initial_model_label,
                    status="interrupted", existing_id=pre_reg_id, custom_title=title,
                    worktree_path=active_prior_wt, last_activity=tracker.last_activity,
                    run_token=run_token, requested_model=requested_model,
                )
