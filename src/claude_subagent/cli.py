#!/usr/bin/env python3
"""
Headless Claude Code Subagent Runner (`claude-subagent`).

Native-grade subagent CLI for Codex, Antigravity, Cursor, Gemini CLI, and terminal
workflows. Zero external dependencies (Python 3.9+ stdlib only).
"""

import argparse
import json
import os
import shlex
import sys
import time
import uuid

from . import __version__
from .configuration import (
    NATIVE_CLAUDE_MODEL_ALIASES,
    _is_executable_file,
    _parse_crouter_list,
    build_config_payload,
    discover_environment,
    find_claude,
    find_crouter,
    format_crouter_provider_lines,
    format_discovery_report,
    format_route_summary,
    format_setup_required_message,
    get_config_path,
    load_config,
    reset_config,
    resolve_effective_route,
    save_config,
)
from .file_storage import normalize_workspace
from .git_inspection import (
    capture_git_baseline,
    detect_worktree_info,
    get_git_changes,
    get_git_head,
    list_git_worktrees,
    resolve_git_outcome,
    snapshot_git_state,
)
from .process_control import (
    _is_pid_alive,
    _pgid_alive,
    _terminate_pid_group,
    run_subprocess_safely,
    run_subprocess_streaming,
)
from .sessions import (
    SessionBusyError,
    _enrich_session_entry,
    _teardown_running_entry,
    clear_sessions,
    delete_session,
    finalize_session,
    get_registry_path,
    get_sessions_data,
    get_sessions_text,
    list_all_sessions,
    list_sessions,
    load_registry,
    make_title,
    record_session,
    register_running_session,
    resolve_session,
    resolve_session_entry,
    save_registry,
    stop_session,
    update_session_pid,
)
from .telemetry import (
    StreamStateTracker,
    _encode_claude_project_dir,
    clean_output,
    extract_actual_model,
    format_delivery_report,
    format_metrics,
    parse_stream_event,
    recover_session_telemetry,
    recover_transcript_with_worktree,
    render_run_output,
    truncate_error,
)

EXIT_SETUP_REQUIRED = 2

TOOL_PRESETS = {
    "coding": "Bash,Edit,Read,Write,Grep,Glob",
    "readonly": "Read,Grep,Glob",
}

PERMISSION_MODES = ["bypassPermissions", "acceptEdits", "default", "plan", "dontAsk", "auto"]
DELEGATION_MODES = ["proactive", "ask-first", "explicit-only"]
FOLLOWUP_VERBS = ("send", "reply", "followup", "resume", "fork")


# ---------------------------------------------------------------------------
# Output & Input Helpers
# ---------------------------------------------------------------------------

def _dump_json(payload) -> str:
    return json.dumps(payload, indent=2, ensure_ascii=False)


def _print_cli_error(message: str, *, as_json: bool = False, extra: dict = None) -> int:
    if as_json:
        body = {"ok": False}
        if extra:
            body.update(extra)
        body["error"] = message
        print(_dump_json(body))
    else:
        print(message, file=sys.stderr)
    return 1


def _emit_stderr(msg: str, quiet: bool = False):
    if not quiet:
        try:
            sys.stderr.write(msg.rstrip() + "\n")
            sys.stderr.flush()
        except Exception:
            pass


def _read_input_file(value: str):
    if value and "\n" not in value and len(value) < 512:
        try:
            if os.path.isfile(value):
                with open(value, encoding="utf-8") as stream:
                    return stream.read()
        except OSError:
            pass
    return None


def resolve_prompt_input(prompt: str) -> str:
    """Resolve '-' (stdin), an existing file path, or an inline prompt string."""
    if prompt == "-":
        return sys.stdin.read()
    content = _read_input_file(prompt)
    return prompt if content is None else content


def resolve_json_schema_input(schema: str) -> str:
    """Resolve inline JSON schema string or a path to a JSON schema file."""
    content = _read_input_file(schema)
    return schema if content is None else content.strip()


def _resolve_role_defaults(role: str = None, agent: str = None, allowed_tools: str = None, readonly: bool = False) -> tuple:
    """Resolve `--readonly` and `--role research|review|implement` into (agent, allowed_tools)."""
    eff_agent = agent
    eff_tools = allowed_tools or ("readonly" if readonly else None)
    if role:
        role_map = {
            "research": ("workflow-researcher", "readonly"),
            "review": ("workflow-reviewer", "readonly"),
            "implement": ("workflow-implementer", None),
        }
        spec = role_map.get(role.strip().lower())
        if spec:
            agent_name, fallback_tools = spec
            if not eff_agent and os.path.isfile(os.path.expanduser(f"~/.claude/agents/{agent_name}.md")):
                eff_agent = agent_name
            elif not eff_tools and fallback_tools:
                eff_tools = fallback_tools
    return eff_agent, eff_tools


# ---------------------------------------------------------------------------
# Command Construction
# ---------------------------------------------------------------------------

def _append_opt(args_list: list, flag: str, value, *, strip: bool = True):
    if value is not None:
        text = str(value).strip() if strip else str(value)
        if text:
            args_list.extend([flag, text])


def build_command(
    prompt: str,
    backend: str = None,
    provider: str = None,
    model: str = None,
    resume_uuid: str = None,
    continue_session: bool = False,
    session_id: str = None,
    worktree=None,
    budget=None,
    bare: bool = False,
    strict_mcp: bool = False,
    allowed_tools: str = None,
    disallowed_tools: str = None,
    agent: str = None,
    effort: str = None,
    title: str = None,
    add_dirs: list = None,
    append_system_prompt: str = None,
    permission_mode: str = "bypassPermissions",
    crouter_path: str = None,
    claude_path: str = None,
    output_format: str = "stream-json",
    chrome: bool = False,
    mcp_configs: list = None,
    fork_session: bool = False,
    fallback_model: str = None,
    json_schema: str = None,
    no_session_persistence: bool = False,
    extra_claude_args: list = None,
) -> list:
    """Build exact crouter/claude command line without mutating saved crouter defaults."""
    resolved_crouter = find_crouter() if crouter_path is None else crouter_path
    crouter_usable = _is_executable_file(resolved_crouter)
    norm_backend = (backend or "").strip().lower()
    norm_provider = (provider or "").strip()
    eff_format = output_format or "stream-json"

    claude_args = ["-p", prompt, "--output-format", eff_format]
    if eff_format == "stream-json":
        claude_args.append("--verbose")
    claude_args.extend(["--permission-mode", permission_mode or "bypassPermissions"])
    claude_args.append("--chrome" if chrome else "--no-chrome")

    if bare:
        claude_args.append("--bare")
    if strict_mcp:
        claude_args.append("--strict-mcp-config")
    for cfg in mcp_configs or []:
        _append_opt(claude_args, "--mcp-config", cfg)

    if allowed_tools and allowed_tools.strip():
        claude_args.extend(["--tools", TOOL_PRESETS.get(allowed_tools.strip().lower(), allowed_tools.strip())])

    for flag, val in (
        ("--disallowedTools", disallowed_tools),
        ("--agent", agent),
        ("--effort", effort),
        ("-n", title),
    ):
        _append_opt(claude_args, flag, val)

    for directory in add_dirs or []:
        if directory and directory.strip():
            claude_args.extend(["--add-dir", os.path.abspath(directory.strip())])
    if append_system_prompt:
        claude_args.extend(["--append-system-prompt", append_system_prompt])

    _append_opt(claude_args, "--fallback-model", fallback_model)
    _append_opt(claude_args, "--json-schema", json_schema)
    if no_session_persistence:
        claude_args.append("--no-session-persistence")

    if resume_uuid:
        claude_args.extend(["--resume", resume_uuid])
        if fork_session:
            claude_args.append("--fork-session")
    elif continue_session:
        claude_args.append("--continue")
        if fork_session:
            claude_args.append("--fork-session")
    elif session_id and not no_session_persistence:
        claude_args.extend(["--session-id", session_id])

    if str(worktree).lower() in ("true", "1") or worktree is True:
        claude_args.append("--worktree")
    elif isinstance(worktree, str) and worktree.strip():
        claude_args.extend(["--worktree", worktree.strip()])

    _append_opt(claude_args, "--max-budget-usd", budget)
    if extra_claude_args:
        claude_args.extend(extra_claude_args)

    want_native = norm_backend == "native" or norm_provider == "claude"
    if norm_backend == "crouter" and not crouter_usable:
        raise ValueError(
            "Configured backend is 'crouter', but `crouter` was not found in PATH (or CLAUDE_SUBAGENT_CROUTER). "
            "Install crouter or re-run `claude-subagent setup --backend native --provider claude`."
        )

    if crouter_usable and not want_native:
        if norm_provider in ("", "default", "auto", "native"):
            cmd = [resolved_crouter, "run"] + (["--once", "--model", model] if model else [])
        else:
            cmd = [resolved_crouter, norm_provider, "--once"] + (["--model", model] if model else [])
        return cmd + ["--"] + claude_args

    if norm_provider not in ("", "default", "auto", "native", "claude"):
        raise ValueError(
            f"--provider '{norm_provider}' requires `crouter` in PATH (or CLAUDE_SUBAGENT_CROUTER). "
            "Omit --provider or pass --provider claude to run native Claude Code directly."
        )
    resolved_claude = find_claude() if claude_path is None else claude_path
    if model:
        claude_args.extend(["--model", model])
    return [resolved_claude] + claude_args


# ---------------------------------------------------------------------------
# Core Subagent Execution
# ---------------------------------------------------------------------------

def _resolve_mcp_strictness(with_mcp: bool, strict_mcp: bool, mcp_configs: list, policies: dict) -> bool:
    return False if with_mcp else (True if (strict_mcp or mcp_configs) else bool(policies.get("strictMcp", True)))


def _resolve_session_target(target_cwd: str, resume: str, continue_session: bool, fork_session: bool) -> tuple:
    entry = None
    if resume:
        entry = resolve_session_entry(target_cwd, resume)
        if not entry:
            return None, None, None, None, f"Error: Could not find session '{resume}' in {target_cwd}.\n\n{get_sessions_text(target_cwd)}"
    elif continue_session:
        entry = resolve_session_entry(target_cwd, "latest")
    if not entry:
        return None, None, None, None, None
    return entry["session_id"], (None if fork_session else entry.get("id")), entry.get("title"), entry.get("worktree_path"), None


def execute_subagent(
    prompt: str, cwd: str = None, resume: str = None, continue_session: bool = False,
    worktree: str = None, model: str = None, provider: str = None, budget: float = None,
    timeout: int = None, bare: bool = False, strict_mcp: bool = False, with_mcp: bool = False,
    mcp_configs: list = None, chrome: bool = False, allowed_tools: str = None,
    disallowed_tools: str = None, agent: str = None, role: str = None, readonly: bool = False,
    effort: str = None, title: str = None, add_dirs: list = None,
    append_system_prompt: str = None, permission_mode: str = None,
    allow_unconfigured: bool = False, max_output_chars: int = None, raw_json: bool = False,
    json_output: bool = False, dry_run: bool = False, quiet: bool = False,
    fork_session: bool = False, fallback_model: str = None, json_schema: str = None,
    ephemeral: bool = False, extra_claude_args: list = None,
) -> tuple:
    """Execute Claude subagent and return (exit_code: int, output_text: str)."""
    def error_result(message: str, text: str = None) -> tuple:
        if json_output:
            return 1, _dump_json({"ok": False, "status": "error", "exitCode": 1, "error": message})
        return 1, message if text is None else text

    target_cwd = normalize_workspace(cwd)
    if not os.path.isdir(target_cwd):
        return error_result(f"Error: Target directory does not exist or is not a directory: {target_cwd}")

    prompt = resolve_prompt_input(prompt)
    if not prompt or not prompt.strip():
        return error_result("Error: Prompt is empty.")

    eff_agent, eff_allowed_tools = _resolve_role_defaults(role=role, agent=agent, allowed_tools=allowed_tools, readonly=readonly)
    config = load_config()
    try:
        eff_backend, eff_provider, eff_model, cfg_perm, route_source = resolve_effective_route(
            config=config, cli_provider=provider, cli_model=model, agent=eff_agent, allow_unconfigured=allow_unconfigured
        )
    except RuntimeError as e:
        if str(e) == "SETUP_REQUIRED":
            env_info = discover_environment()
            if json_output:
                return EXIT_SETUP_REQUIRED, _dump_json({
                    "ok": False, "status": "setup_required", "exitCode": EXIT_SETUP_REQUIRED,
                    "discovery": env_info,
                    "error": "SETUP_REQUIRED: Run `claude-subagent setup --discover` and persist a default route.",
                })
            return EXIT_SETUP_REQUIRED, format_setup_required_message(env_info)
        return 1, f"Error: {e}"
    except ValueError as e:
        return error_result(str(e), f"Error: {e}")

    eff_permission_mode = permission_mode or cfg_perm or "bypassPermissions"
    eff_strict_mcp = _resolve_mcp_strictness(with_mcp, strict_mcp, mcp_configs, (config or {}).get("policies") or {})
    resolved_schema = resolve_json_schema_input(json_schema) if json_schema else None

    target_session_uuid, target_numeric_id, target_title, prior_worktree_path, sess_err = _resolve_session_target(
        target_cwd, resume, continue_session, fork_session
    )
    if sess_err:
        return error_result(sess_err)

    is_new_session = not (target_session_uuid or continue_session)
    pre_session_uuid = None if (not is_new_session or ephemeral) else str(uuid.uuid4())
    output_format = "json" if raw_json else "stream-json"

    try:
        cmd = build_command(
            prompt=prompt, backend=eff_backend, provider=eff_provider, model=eff_model,
            resume_uuid=target_session_uuid, continue_session=continue_session, session_id=pre_session_uuid,
            worktree=worktree, budget=budget, bare=bare, strict_mcp=eff_strict_mcp,
            allowed_tools=eff_allowed_tools, disallowed_tools=disallowed_tools, agent=eff_agent,
            effort=effort, title=title, add_dirs=add_dirs, append_system_prompt=append_system_prompt,
            permission_mode=eff_permission_mode, output_format=output_format, chrome=chrome,
            mcp_configs=mcp_configs, fork_session=fork_session, fallback_model=fallback_model,
            json_schema=resolved_schema, no_session_persistence=ephemeral, extra_claude_args=extra_claude_args,
        )
    except ValueError as e:
        return error_result(str(e), f"Error: {e}")

    if dry_run:
        return 0, _dump_json({
            "cwd": target_cwd, "routeSource": route_source, "backend": eff_backend,
            "provider": eff_provider, "model": eff_model, "agent": eff_agent,
            "allowedTools": eff_allowed_tools, "permissionMode": eff_permission_mode,
            "strictMcp": eff_strict_mcp, "chrome": chrome, "ephemeral": ephemeral,
            "forkSession": fork_session, "sessionId": target_session_uuid or pre_session_uuid,
            "command": cmd, "shell": " ".join(shlex.quote(x) for x in cmd),
        })

    git_baseline = capture_git_baseline(target_cwd, worktree, prior_worktree_path, head_fn=get_git_head)
    active_prior_wt = git_baseline["active_prior_wt"]
    cfg_default_model = (config or {}).get("defaultRoute", {}).get("model") if not model else None
    initial_model_label = eff_model or cfg_default_model or eff_provider or "default"

    pre_reg_id = None
    pre_reg_title = make_title(prompt, title) if (title or not target_title) else target_title
    provisional_uuid = pre_session_uuid or target_session_uuid
    run_token = None

    if not ephemeral and provisional_uuid and not fork_session:
        run_token = uuid.uuid4().hex
        try:
            pre_reg_id, pre_reg_title = register_running_session(
                target_cwd, provisional_uuid, prompt, initial_model_label,
                existing_id=target_numeric_id, custom_title=title, worktree_path=active_prior_wt, run_token=run_token,
            )
        except SessionBusyError as error:
            return error_result(str(error))

    tracker = StreamStateTracker(initial_session_id=None if fork_session else provisional_uuid)
    started_at = time.monotonic()
    sess_tag = f"#{pre_reg_id}" if pre_reg_id else ("fork" if fork_session else "ephemeral")
    _emit_stderr(
        f"[claude-subagent] Session {sess_tag} (\"{pre_reg_title}\") started | "
        f"route={eff_provider or eff_backend}/{initial_model_label} | cwd={target_cwd}",
        quiet=quiet,
    )

    def _on_stream_line(line: str):
        activity = tracker.consume_line(line)
        if activity:
            _emit_stderr(
                f"[claude-subagent {sess_tag} +{time.monotonic() - started_at:.1f}s · turn {tracker.turns}] {activity}",
                quiet=quiet,
            )

    def _on_start(pid: int):
        if pre_reg_id is not None:
            update_session_pid(target_cwd, pre_reg_id, pid, run_token=run_token)

    finalized = False
    try:
        try:
            returncode, stdout, stderr = run_subprocess_streaming(
                cmd, target_cwd, timeout=timeout,
                on_line=_on_stream_line if output_format == "stream-json" else None,
                on_start=_on_start,
            )
        except FileNotFoundError as e:
            if pre_reg_id is not None and provisional_uuid:
                finalize_session(
                    target_cwd, provisional_uuid, prompt, initial_model_label,
                    status="failed", existing_id=pre_reg_id, custom_title=title,
                    worktree_path=active_prior_wt, last_activity=f"Launch error: {e}", run_token=run_token,
                )
                finalized = True
            return error_result(f"Error launching Claude subagent: {e}")

        elapsed_sec = time.monotonic() - started_at
        payload = clean_output(stdout)
        worktree_path, worktree_branch, git_inspect_dir, git_summary, git_files = resolve_git_outcome(
            target_cwd, worktree, git_baseline, payload
        )

        success = returncode == 0 and payload is not None and not payload.get("is_error")
        final_status = "completed" if success else ("interrupted" if returncode == -1 else "failed")
        candidate_uuid = (
            (payload.get("session_id") if payload else None)
            or tracker.session_id
            or (None if fork_session else (target_session_uuid or pre_session_uuid))
        )
        recovered = (
            recover_transcript_with_worktree(
                target_cwd, candidate_uuid,
                worktree_path=git_inspect_dir if git_inspect_dir != target_cwd else None,
                recover_fn=recover_session_telemetry,
            )
            if (payload is None and candidate_uuid)
            else {}
        )

        actual_model = extract_actual_model(
            payload, tracker.model or recovered.get("model") or eff_model or cfg_default_model or eff_provider or "default"
        )
        last_activity = tracker.last_activity or recovered.get("last_activity")
        effective_turns = tracker.turns or recovered.get("num_turns")
        result_text = (
            (payload.get("result", "") or tracker.last_text or "")
            if payload
            else (tracker.last_text or stdout.strip() or stderr.strip())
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
            numeric_id, resolved_title = finalize_session(
                target_cwd, session_uuid, prompt, actual_model,
                status=final_status, existing_id=pre_reg_id if pre_reg_id is not None else target_numeric_id,
                custom_title=title, worktree_path=worktree_path, last_activity=last_activity, run_token=run_token,
            )
            finalized = True
            persisted = resolve_session_entry(target_cwd, str(numeric_id))
            if persisted and persisted.get("status") == "stopped" and (run_token is None or persisted.get("run_token") == run_token):
                final_status = "stopped"
        else:
            numeric_id, resolved_title = None, make_title(prompt, title) if title else (target_title or "Ephemeral")

        _emit_stderr(
            f"[claude-subagent] Session {f'#{numeric_id}' if numeric_id else 'ephemeral'} finished: {final_status} ({elapsed_sec:.1f}s)",
            quiet=quiet,
        )
        if raw_json:
            return (0 if returncode == 0 else 1), (_dump_json(payload) if payload else stdout)

        if payload and payload.get("is_error") and payload.get("result"):
            error_blob = str(payload["result"]) + (f"\n{stderr.strip()}" if stderr and stderr.strip() else "")
        else:
            error_blob = stderr or stdout

        rendered = render_run_output(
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
            },
            json_output=json_output,
        )
        return (0 if success else 1), rendered
    finally:
        if not finalized and pre_reg_id is not None and provisional_uuid:
            try:
                finalize_session(
                    target_cwd, provisional_uuid, prompt, tracker.model or initial_model_label,
                    status="interrupted", existing_id=pre_reg_id, custom_title=title,
                    worktree_path=active_prior_wt, last_activity=tracker.last_activity, run_token=run_token,
                )
            except Exception:
                pass


# ---------------------------------------------------------------------------
# Setup, Config, Models, Doctor, Sessions & Native-Verb Handlers
# ---------------------------------------------------------------------------

def _parse_scenario_args(items: list, existing: dict = None) -> dict:
    """Parse repeatable `--scenario name=provider:model` (or `name=provider`) entries."""
    out = dict(existing or {})
    for raw in items or []:
        if "=" not in raw:
            raise ValueError(f"Invalid --scenario '{raw}'. Expected format: name=provider:model")
        name, rhs = [part.strip() for part in raw.split("=", 1)]
        if not name or not rhs:
            raise ValueError(f"Invalid --scenario '{raw}'. Expected format: name=provider:model")
        prov, mod = [part.strip() for part in rhs.split(":", 1)] if ":" in rhs else (rhs, None)
        out[name] = {"backend": "native" if prov == "claude" else "crouter", "provider": prov, "model": mod}
    return out


def handle_setup(argv: list) -> int:
    parser = argparse.ArgumentParser(
        prog="claude-subagent setup",
        description="Discover available models/providers and persist default subagent route & policies.",
    )
    parser.add_argument("--discover", action="store_true", help="Inspect available Claude CLI / crouter models without writing config")
    parser.add_argument("--json", dest="as_json", action="store_true", help="Output discovery or saved config as JSON")
    parser.add_argument("--backend", choices=["crouter", "native"], default=None, help="Execution backend (crouter or native)")
    parser.add_argument("--provider", default=None, help="Default provider (e.g. openrouter, ollama, claude)")
    parser.add_argument("-m", "--model", default=None, help="Default model ID/alias")
    parser.add_argument("--delegation-mode", choices=DELEGATION_MODES, default=None, help="Default team delegation posture")
    parser.add_argument("--permission-mode", choices=PERMISSION_MODES, default=None, help="Default Claude permission mode")
    parser.add_argument("--usage-policy", default=None, help="Free-form delegation/usage rules or reminders saved for agents")
    parser.add_argument("--scenario", action="append", default=None, help="Optional per-agent/scenario route override as name=provider:model (repeatable)")
    parser.add_argument("--note", default=None, help="Optional human note recorded in config")
    parser.add_argument("--strict-mcp-default", dest="strict_mcp_default", action="store_true", default=None, help="Default to --strict-mcp-config for fast headless starts (default: true)")
    parser.add_argument("--with-mcp-default", dest="strict_mcp_default", action="store_false", help="Default to loading global MCP servers on headless runs")
    parser.add_argument("--replace", action="store_true", help="Replace existing configuration instead of merging partial flags")

    args = parser.parse_args(argv)
    env_info = discover_environment()
    if args.discover:
        print(_dump_json(env_info) if args.as_json else format_discovery_report(env_info))
        return 0

    write_vals = (
        args.backend, args.provider, args.model, args.delegation_mode, args.permission_mode,
        args.usage_policy, args.scenario, args.note, args.strict_mcp_default,
    )
    if all(v is None for v in write_vals):
        if not sys.stdin.isatty():
            print(_dump_json(env_info) if args.as_json else format_setup_required_message(env_info))
            return EXIT_SETUP_REQUIRED

        print(format_discovery_report(env_info))
        print("\n--- Interactive First-Run Setup (saved as persistent default) ---")
        default_backend = "crouter" if env_info["crouter"]["installed"] else "native"
        backend = input(f"Backend [crouter/native] ({default_backend}): ").strip() or default_backend
        default_prov = "claude" if backend == "native" else (env_info["crouter"].get("activeSelection") or "openrouter")
        provider = input(f"Default provider ({default_prov}): ").strip() or default_prov
        model = input("Default model ID (leave blank for provider default): ").strip() or None
        delegation_mode = input("Delegation mode [proactive/ask-first/explicit-only] (proactive): ").strip() or "proactive"
        usage_policy = input("Optional usage policy / reminder note (blank for none): ").strip() or ""
        path = save_config(build_config_payload(backend=backend, provider=provider, model=model, delegation_mode=delegation_mode, usage_policy=usage_policy))
        print(f"\nSaved persistent configuration to: {path}")
        return 0

    existing = {} if args.replace else (load_config() or {})
    existing_route = existing.get("defaultRoute") or {}
    existing_pol = existing.get("policies") or {}
    try:
        scenarios = _parse_scenario_args(args.scenario, existing=existing_pol.get("scenarioOverrides") or {})
    except ValueError as e:
        return _print_cli_error(f"Error: {e}")

    resolved_backend = args.backend or (
        "native"
        if args.provider == "claude"
        else ("crouter" if args.provider else (existing_route.get("backend") or ("crouter" if env_info["crouter"]["installed"] else "native")))
    )
    cfg = build_config_payload(
        backend=resolved_backend,
        provider=args.provider if args.provider is not None else existing_route.get("provider"),
        model=args.model if args.model is not None else existing_route.get("model"),
        delegation_mode=args.delegation_mode if args.delegation_mode is not None else existing_pol.get("delegationMode", "proactive"),
        usage_policy=args.usage_policy if args.usage_policy is not None else existing_pol.get("usagePolicy", ""),
        scenario_overrides=scenarios,
        permission_mode=args.permission_mode if args.permission_mode is not None else existing_pol.get("permissionMode", "bypassPermissions"),
        note=args.note if args.note is not None else existing_route.get("note"),
        strict_mcp=args.strict_mcp_default if args.strict_mcp_default is not None else existing_pol.get("strictMcp", True),
    )
    path = save_config(cfg)
    if args.as_json:
        print(_dump_json({"configPath": path, "config": cfg}))
    else:
        print(f"Saved persistent configuration to: {path}")
        print(_dump_json(cfg))
    return 0


def handle_config(argv: list) -> int:
    parser = argparse.ArgumentParser(prog="claude-subagent config", description="Inspect or reset persistent claude-subagent configuration.")
    parser.add_argument("action", choices=["show", "path", "reset"], help="Config action")
    args = parser.parse_args(argv)

    if args.action == "path":
        print(get_config_path())
        return 0
    if args.action == "reset":
        print("Reset persistent configuration." if reset_config() else "No configuration file existed.")
        return 0

    cfg = load_config()
    if cfg is None:
        print(f"Not configured yet (expected path: {get_config_path()}). Run `claude-subagent setup --discover`.")
        return EXIT_SETUP_REQUIRED
    print(_dump_json(cfg))
    return 0


def handle_models(argv: list) -> int:
    parser = argparse.ArgumentParser(
        prog="claude-subagent models",
        description="List saved default route, native Claude aliases, and configured crouter provider models.",
    )
    parser.add_argument("--json", dest="as_json", action="store_true", help="Output machine-readable JSON")
    args = parser.parse_args(argv)

    env_info = discover_environment()
    default_route = (env_info.get("config") or {}).get("defaultRoute")
    if args.as_json:
        print(_dump_json({
            "configured": env_info["configured"],
            "defaultRoute": default_route,
            "nativeAliases": list(NATIVE_CLAUDE_MODEL_ALIASES),
            "claudeAvailable": env_info["claude"]["available"],
            "crouter": env_info["crouter"],
            "agents": env_info["agents"],
        }))
        return 0

    lines = [
        "### Available Subagent Models & Routes",
        f"- **Saved Default**: {format_route_summary(default_route)}" if default_route else "- **Saved Default**: not configured yet (`claude-subagent setup --discover`)",
        f"- **Native Claude Aliases** (`-m sonnet|opus|haiku|fable` auto-routes to native `claude`): {', '.join(f'`{a}`' for a in NATIVE_CLAUDE_MODEL_ALIASES)}",
    ]
    cr = env_info["crouter"]
    if cr["installed"] and cr["providers"]:
        lines.append("- **Configured `crouter` Providers** (`--provider <p> [-m <model>]`):")
        lines.extend(format_crouter_provider_lines(cr["providers"]))
    else:
        lines.append("- **crouter**: not installed or no providers configured")
    lines.extend(["", "Usage: `claude-subagent -m <model> \"<task>\"` or `claude-subagent --provider <p> -m <model> \"<task>\"`"])
    print("\n".join(lines))
    return 0


def handle_doctor(argv: list) -> int:
    parser = argparse.ArgumentParser(
        prog="claude-subagent doctor",
        description="Read-only health check for claude-subagent config, binaries, routes, and workspace sessions.",
    )
    parser.add_argument("-C", "--cwd", "--workspace", dest="cwd", default=os.getcwd(), help="Target workspace directory")
    parser.add_argument("--json", dest="as_json", action="store_true", help="Output machine-readable JSON")
    args = parser.parse_args(argv)

    target_cwd = normalize_workspace(args.cwd)
    env_info = discover_environment()
    cfg = env_info.get("config")
    sessions = get_sessions_data(target_cwd) if os.path.isdir(target_cwd) else []
    running_count = sum(1 for s in sessions if s.get("effective_status") == "running")
    interrupted_count = sum(1 for s in sessions if s.get("effective_status") == "interrupted")

    policies = (cfg or {}).get("policies") or {}
    default_route = (cfg or {}).get("defaultRoute") or {}
    if args.as_json:
        print(_dump_json({
            "ok": bool(env_info["claude"]["available"] and env_info["configured"]),
            "version": __version__,
            "cwd": target_cwd,
            "configPath": env_info["configPath"],
            "configured": env_info["configured"],
            "effectiveDefaultRoute": default_route if cfg else None,
            "policies": {
                "delegationMode": policies.get("delegationMode") if cfg else None,
                "permissionMode": policies.get("permissionMode") if cfg else None,
                "strictMcpDefault": policies.get("strictMcp", True) if cfg else True,
                "usagePolicy": policies.get("usagePolicy") if cfg else None,
                "scenarioOverrides": policies.get("scenarioOverrides", {}) if cfg else {},
            },
            "claude": env_info["claude"],
            "crouter": env_info["crouter"],
            "agents": env_info["agents"],
            "sessionsSummary": {
                "registryPath": get_registry_path(target_cwd),
                "total": len(sessions),
                "running": running_count,
                "interrupted": interrupted_count,
            },
            "nextStep": None if env_info["configured"] else "Run `claude-subagent setup --discover` and persist a default route.",
        }))
        return 0

    lines = [f"### claude-subagent Doctor (`v{__version__}`)", format_discovery_report(env_info)]
    if cfg:
        lines.append(f"- **Default Route**: {format_route_summary(default_route)}")
        lines.append(
            f"- **Headless Defaults**: `strictMcp={policies.get('strictMcp', True)}`, "
            f"`permissionMode={policies.get('permissionMode', 'bypassPermissions')}`, "
            f"`delegationMode={policies.get('delegationMode', 'proactive')}`"
        )
        if policies.get("usagePolicy"):
            lines.append(f"- **Usage Policy**: {policies['usagePolicy']}")
    else:
        lines.append("- **Next Step**: Run `claude-subagent setup --discover` and persist a default route.")
    lines.append(f"- **Workspace Sessions** (`{target_cwd}`): {len(sessions)} total (running: {running_count}, interrupted: {interrupted_count})")
    print("\n".join(lines))
    return 0


def handle_sessions(argv: list) -> int:
    parser = argparse.ArgumentParser(
        prog="claude-subagent sessions",
        description="Inspect, show details, stop, delete, or clear workspace-bound subagent sessions.",
    )
    parser.add_argument("action", nargs="?", default="list", choices=["list", "show", "stop", "delete", "clear"], help="Session action (default: list)")
    parser.add_argument("target", nargs="?", default=None, help="Session #id or UUID for show/stop/delete")
    parser.add_argument("-C", "--cwd", "--workspace", dest="cwd", default=os.getcwd(), help="Target workspace directory")
    parser.add_argument("--all", dest="show_all", action="store_true", help="List sessions across all tracked workspaces")
    parser.add_argument("--json", dest="as_json", action="store_true", help="Output machine-readable JSON")
    args = parser.parse_args(argv)
    target_cwd = normalize_workspace(args.cwd)

    if args.action == "list":
        sessions = list_all_sessions() if args.show_all else get_sessions_data(target_cwd)
        if args.as_json:
            print(_dump_json({
                "cwd": None if args.show_all else target_cwd,
                "all": args.show_all,
                "registryPath": None if args.show_all else get_registry_path(target_cwd),
                "sessions": sessions,
            }))
        else:
            list_sessions(target_cwd, show_all=args.show_all)
        return 0

    if args.action == "show":
        if not args.target:
            return _print_cli_error("Error: `sessions show` requires a session ID (e.g. `1`, `#1`, or `latest`).", as_json=args.as_json)
        entry = resolve_session_entry(target_cwd, args.target)
        if not entry:
            return _print_cli_error(f"Session '{args.target}' not found in workspace: {target_cwd}", as_json=args.as_json)

        enriched = next(
            (s for s in get_sessions_data(target_cwd) if s.get("id") == entry.get("id")),
            _enrich_session_entry(entry, workspace_cwd=target_cwd),
        )
        wt = enriched.get("worktree_path")
        rec = recover_transcript_with_worktree(target_cwd, enriched.get("session_id"), worktree_path=wt, recover_fn=recover_session_telemetry)
        enriched["transcript"] = rec
        if args.as_json:
            print(_dump_json({"ok": True, "cwd": target_cwd, "session": enriched}))
            return 0

        lines = [
            f"### Session #{enriched.get('id')} — {enriched.get('title')}",
            f"- **Workspace**: `{target_cwd}`",
            f"- **UUID**: `{enriched.get('session_id')}`",
            f"- **Status**: `{enriched.get('effective_status', enriched.get('status', 'completed'))}`",
            f"- **Model**: `{enriched.get('model')}` | **Turns**: {enriched.get('turns')}",
            f"- **Updated**: {enriched.get('updated_at')}",
        ]
        if wt:
            lines.append(f"- **Worktree**: `{wt}`")
        act = enriched.get("last_activity") or rec.get("last_activity")
        if act:
            lines.append(f"- **Last Activity**: {act}")
        if rec.get("transcript_path"):
            lines.append(f"- **Transcript**: `{rec['transcript_path']}`")
        print("\n".join(lines))
        return 0

    if args.action == "stop":
        if not args.target:
            return _print_cli_error("Error: `stop` requires a session ID (e.g. `1` or `latest`).", as_json=args.as_json)
        res = stop_session(target_cwd, args.target)
        if args.as_json:
            print(_dump_json(res))
            return 0 if res.get("ok") else 1
        if res.get("ok"):
            verb = "Stopped running" if res.get("wasRunning") else "Session already idle"
            print(f"{verb}: #{res['id']} (status: {res['status']})")
            return 0
        return _print_cli_error(res.get("error"), as_json=False)

    if args.action == "delete":
        if not args.target:
            return _print_cli_error("Error: `sessions delete` requires a session ID.", as_json=args.as_json)
        entry = resolve_session_entry(target_cwd, args.target)
        if entry:
            ok_stop, _, _, msg = _teardown_running_entry(
                entry, invalid_pid_suffix="record preserved", failed_term_suffix="record preserved",
                is_pid_alive_fn=_is_pid_alive, pgid_alive_fn=_pgid_alive, terminate_fn=_terminate_pid_group,
            )
            if not ok_stop:
                return _print_cli_error(msg, as_json=args.as_json, extra={"cwd": target_cwd, "target": args.target, "terminated": False})
        ok = bool(entry and delete_session(target_cwd, args.target, expected_entry=entry))
        if args.as_json:
            print(_dump_json({"ok": ok, "cwd": target_cwd, "target": args.target}))
            return 0 if ok else 1
        if ok:
            print(f"Deleted session '{args.target}' for: {target_cwd}")
            return 0
        return _print_cli_error(f"Session '{args.target}' not found or changed while deleting; current record preserved")

    removed = clear_sessions(target_cwd)
    if args.as_json:
        print(_dump_json({"ok": True, "cwd": target_cwd, "removed": removed}))
    else:
        print(f"Cleared {removed} session(s) for: {target_cwd}")
    return 0


def _handle_target_verb(action: str, argv: list) -> int:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("-C", "--cwd", "--workspace", dest="cwd", default=os.getcwd())
    parser.add_argument("--json", dest="as_json", action="store_true")
    parser.add_argument("positionals", nargs="*")
    ns, _ = parser.parse_known_args(argv)
    cmd_argv = [action] + ([ns.positionals[0]] if ns.positionals else []) + ["--cwd", ns.cwd]
    if ns.as_json:
        cmd_argv.append("--json")
    return handle_sessions(cmd_argv)


# ---------------------------------------------------------------------------
# Main CLI Entrypoint
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="claude-subagent",
        description=(
            "Native-grade headless Claude Code subagent runner with target-workspace session binding, "
            "flexible model selection, fast headless defaults, live progress streaming, and git worktree isolation.\n\n"
            "Quick commands:\n"
            "  claude-subagent \"<task>\"                        Spawn in current dir (or pass -C <dir>)\n"
            "  claude-subagent -C <dir> \"<task>\"               Spawn bound to target workspace <dir>\n"
            "  claude-subagent -m <model> \"<task>\"             One-shot model override (keeps default otherwise)\n"
            "  claude-subagent -w \"<task>\"                     Spawn in an isolated git worktree\n"
            "  claude-subagent --readonly \"<task>\"             Spawn a read-only scout/reviewer\n"
            "  claude-subagent send <id> \"<message>\"           Continue session #id in target workspace\n"
            "  claude-subagent fork <id> \"<message>\"           Branch session #id into a new #id\n"
            "  claude-subagent ps [--all]                      List sessions in workspace (or across all)\n"
            "  claude-subagent show|stop|rm <id>               Inspect, stop, or remove session #id\n"
            "  claude-subagent models [--json]                 List saved default, native aliases & crouter models\n"
            "  claude-subagent doctor [--json]                 Check config, binaries & workspace sessions\n"
            "  claude-subagent setup | config | sessions"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("positionals", nargs="*", help="Task prompt (positional shorthand for -p/--prompt)")
    parser.add_argument("-V", "--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("-p", "--prompt", default=None, help="Task prompt, file path, or '-' to read from stdin")
    parser.add_argument("-l", "--list", "--list-sessions", dest="list_sessions", action="store_true", help="List numbered subagent sessions for the target workspace")
    parser.add_argument("--delete-session", default=None, help="Remove a session entry by number (e.g. 1 or #1) or UUID")
    parser.add_argument("--clear-sessions", action="store_true", help="Clear all recorded session entries for the target workspace")
    parser.add_argument("--provider", default=None, help="One-shot provider override (bypasses persisted default; use 'claude' for native Anthropic)")
    parser.add_argument("-m", "--model", default=None, help="One-shot model override (auto-routes native sonnet/opus/haiku/fable/claude-*, else inherits default provider)")
    parser.add_argument("--fallback-model", default=None, help="Comma-separated fallback model(s) passed to Claude --fallback-model")
    parser.add_argument("--allow-unconfigured", action="store_true", help="Bypass the first-run setup gate for a one-off invocation")
    parser.add_argument("-C", "--cwd", "--workspace", dest="cwd", default=os.getcwd(), help="Target workspace directory (sessions #1, #2 bind to this folder)")
    parser.add_argument("-r", "--resume", default=None, help="Resume session by number (e.g. -r 1 or -r #2), or UUID")
    parser.add_argument("-c", "--continue-session", action="store_true", help="Continue the most recent session in the target workspace")
    parser.add_argument("--fork", "--fork-session", dest="fork_session", action="store_true", help="When used with -r, -c, or fork verb, branch into a new numbered session (--fork-session)")
    parser.add_argument("--ephemeral", "--no-session-persistence", dest="ephemeral", action="store_true", help="Skip saving session transcript and registry entry (--no-session-persistence)")
    parser.add_argument("-w", "--worktree", nargs="?", const=True, default=None, help="Create or use a git worktree for isolated execution (optional branch/worktree name)")
    parser.add_argument("-n", "--name", "--title", dest="title", default=None, help="Custom display title for this session (auto-derived from prompt if omitted)")
    parser.add_argument("--agent", default=None, help="Invoke a specific Claude Code agent definition (from ~/.claude/agents/ or .claude/agents/)")
    parser.add_argument("--role", choices=["research", "review", "implement"], default=None, help="Quick role preset (maps to workflow-researcher/reviewer/implementer or readonly fallback)")
    parser.add_argument("-R", "--readonly", action="store_true", help="Read-only shorthand (equivalent to --allowed-tools readonly)")
    parser.add_argument("--effort", default=None, choices=["low", "medium", "high", "xhigh", "max"], help="Reasoning effort level for this session")
    parser.add_argument("--permission-mode", default=None, choices=PERMISSION_MODES, help="Claude Code permission mode override (default from config or bypassPermissions)")
    parser.add_argument("--budget", default=None, help="Max budget in USD (e.g. 0.50)")
    parser.add_argument("--timeout", type=int, default=None, help="Optional command timeout in seconds (default: none / unlimited; pass 0 to disable)")
    parser.add_argument("--max-output-chars", type=int, default=None, help="Optional cap on delivery report length in chars (default: unlimited)")
    parser.add_argument("--allowed-tools", default=None, help="Optional comma-separated tool whitelist or preset ('coding', 'readonly')")
    parser.add_argument("--tools", default=None, help=argparse.SUPPRESS)
    parser.add_argument("--disallowed-tools", default=None, help="Optional comma-separated tools to deny (passed to --disallowedTools)")
    parser.add_argument("--add-dir", action="append", default=None, help="Additional directory to grant tool access to (repeatable)")
    parser.add_argument("--append-system-prompt", default=None, help="Append instructions to the default Claude Code system prompt")
    parser.add_argument("--json-schema", default=None, help="JSON Schema string or path to a schema file for structured output (--json-schema)")
    parser.add_argument("--bare", action="store_true", help="Minimal mode: pass native --bare (skips hooks, plugins, and settings)")
    parser.add_argument("--strict-mcp", "--strict-mcp-config", dest="strict_mcp", action="store_true", help="Skip external MCP servers via native --strict-mcp-config (enabled by default)")
    parser.add_argument("--with-mcp", action="store_true", help="Load global/project MCP servers instead of skipping them via --strict-mcp-config")
    parser.add_argument("--mcp-config", action="append", default=None, help="Load specific MCP config JSON file or string (repeatable, implies --strict-mcp-config)")
    parser.add_argument("--chrome", action="store_true", help="Enable Claude in Chrome integration (disabled via --no-chrome by default)")
    parser.add_argument("-q", "--quiet", action="store_true", help="Suppress live progress lines emitted to stderr")
    parser.add_argument("--json", dest="json_output", action="store_true", help="Emit structured machine-readable JSON delivery envelope to stdout")
    parser.add_argument("--raw-json", action="store_true", help="Print raw Claude JSON result payload instead of formatted report")
    parser.add_argument("--dry-run", action="store_true", help="Print resolved route & command as JSON without invoking Claude")
    return parser


def main(argv=None):
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    verb = raw_argv[0] if raw_argv else None

    direct_handlers = {
        "setup": handle_setup,
        "config": handle_config,
        "models": handle_models,
        "doctor": handle_doctor,
        "sessions": handle_sessions,
    }
    if verb in direct_handlers:
        sys.exit(direct_handlers[verb](raw_argv[1:]))
    if verb in ("list", "ps"):
        sys.exit(handle_sessions(["list"] + raw_argv[1:]))
    if verb == "clear":
        sys.exit(handle_sessions(["clear"] + raw_argv[1:]))

    target_verbs = {"show": "show", "stop": "stop", "rm": "delete", "close": "delete"}
    if verb in target_verbs:
        sys.exit(_handle_target_verb(target_verbs[verb], raw_argv[1:]))

    sub_verb = None
    preset_resume = None
    if verb == "run" or verb in FOLLOWUP_VERBS:
        sub_verb = verb
        raw_argv = raw_argv[1:]
        if sub_verb in FOLLOWUP_VERBS and raw_argv and not raw_argv[0].startswith("-") and raw_argv[0] != "--":
            preset_resume, raw_argv = raw_argv[0], raw_argv[1:]

    if "--" in raw_argv:
        sep_idx = raw_argv.index("--")
        cli_argv, extra_claude_args = raw_argv[:sep_idx], raw_argv[sep_idx + 1:]
    else:
        cli_argv, extra_claude_args = raw_argv, None

    parser = build_parser()
    args = parser.parse_args(cli_argv)

    json_flag = ["--json"] if args.json_output else []
    if args.clear_sessions:
        sys.exit(handle_sessions(["clear", "--cwd", args.cwd] + json_flag))
    if args.delete_session:
        sys.exit(handle_sessions(["delete", args.delete_session, "--cwd", args.cwd] + json_flag))
    if args.list_sessions:
        sys.exit(handle_sessions(["list", "--cwd", args.cwd] + json_flag))

    pos = list(args.positionals or [])
    if sub_verb in FOLLOWUP_VERBS and not preset_resume and not args.resume and pos:
        preset_resume = pos.pop(0)

    eff_resume = args.resume or preset_resume
    eff_fork = args.fork_session or (sub_verb == "fork")
    if sub_verb in FOLLOWUP_VERBS and not eff_resume and not args.continue_session:
        sys.exit(_print_cli_error(f"Error: `{sub_verb}` requires a session ID (e.g. `claude-subagent {sub_verb} 1 \"...\"`)."))

    eff_prompt = args.prompt or (" ".join(pos) if pos else None)
    eff_worktree = args.worktree
    if not eff_prompt and not sys.stdin.isatty():
        stdin_data = sys.stdin.read()
        if stdin_data and stdin_data.strip():
            eff_prompt = stdin_data

    if not eff_prompt and isinstance(eff_worktree, str) and (" " in eff_worktree or "\n" in eff_worktree or len(eff_worktree) > 40):
        eff_prompt, eff_worktree = eff_worktree, True

    if not eff_prompt:
        if sub_verb in FOLLOWUP_VERBS:
            sys.exit(_print_cli_error(f"Error: Missing message for `{sub_verb}`."))
        parser.print_help()
        sys.exit(1)

    exit_code, output = execute_subagent(
        prompt=eff_prompt, cwd=args.cwd, resume=eff_resume, continue_session=args.continue_session,
        worktree=eff_worktree, model=args.model, provider=args.provider, budget=args.budget,
        timeout=args.timeout, bare=args.bare, strict_mcp=args.strict_mcp, with_mcp=args.with_mcp,
        mcp_configs=args.mcp_config, chrome=args.chrome, allowed_tools=args.allowed_tools or args.tools,
        disallowed_tools=args.disallowed_tools, agent=args.agent, role=args.role, readonly=args.readonly,
        effort=args.effort, title=args.title, add_dirs=args.add_dir,
        append_system_prompt=args.append_system_prompt, permission_mode=args.permission_mode,
        allow_unconfigured=args.allow_unconfigured, max_output_chars=args.max_output_chars,
        raw_json=args.raw_json, json_output=args.json_output, dry_run=args.dry_run, quiet=args.quiet,
        fork_session=eff_fork, fallback_model=args.fallback_model, json_schema=args.json_schema,
        ephemeral=args.ephemeral, extra_claude_args=extra_claude_args,
    )
    print(output)
    sys.exit(exit_code)


if __name__ == "__main__":
    main()
