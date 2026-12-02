#!/usr/bin/env python3
"""
Headless Claude Code Subagent Runner (`claude-subagent`).

Native-grade subagent CLI for Codex, Antigravity, Cursor, Gemini CLI, and terminal
workflows. Zero external dependencies (Python 3.9+ stdlib only).

Highlights:
  * Minimal native-like interface: `claude-subagent "task"`, `send <id> "msg"`,
    `fork <id> "msg"`, `ps`, `show <id>`, `stop <id>`, `rm <id>`, `models`, `doctor`.
  * Target-workspace session binding: binds `#1`, `#2`, `-c`, `send`, and `ps`
    strictly to the specified target workspace (`-C` / `--cwd` / `--workspace`),
    normalized via `realpath` so every IDE works identically without host adapters.
  * Flexible model selection with preserved default: keeps configured default
    (`openrouter` / `nvidia/nemotron-3.5-super-vl:free`) while supporting one-shot
    `-m <model>` (auto-routing native `sonnet`/`opus`/`haiku`/`fable`/`claude-*`
    or inheriting `defaultRoute.provider`), `--provider <p>`, and `models`.
  * Fast headless defaults (`--strict-mcp-config`, `--no-chrome`, `bypassPermissions`)
    and live `stream-json` `stderr` progress with crash-safe telemetry recovery.
"""

import argparse
import json
import os
import re
import shlex
import subprocess
import sys
import threading
import time
import uuid

from . import __version__
from .file_storage import (
    fcntl,
    _file_lock,
    _write_json_atomic,
)
from .configuration import (
    NATIVE_CLAUDE_MODEL_ALIASES,
    get_config_path,
    find_crouter,
    find_claude,
    load_config,
    save_config,
    reset_config,
    _parse_crouter_list,
    discover_environment,
    format_discovery_report,
    format_setup_required_message,
    build_config_payload,
    _is_native_claude_model,
    resolve_effective_route,
)
from .sessions import (
    SessionBusyError,
    TAG_STRIP,
    get_state_dir,
    get_registry_path,
    _read_registry_unlocked,
    _stamp_registry_meta,
    load_registry,
    save_registry,
    make_title,
    _enrich_session_entry,
    get_sessions_data,
    list_all_sessions,
    _format_sessions_lines,
    get_sessions_text,
    list_sessions,
    clear_sessions,
    delete_session,
    resolve_session_entry,
    resolve_session,
    _write_session,
    register_running_session,
    update_session_pid,
    finalize_session,
    record_session,
    stop_session,
)
from .process_control import (
    _is_pid_alive,
    _signal_pid_group,
    _signal_process_group,
    _pgid_alive,
    _terminate_pid_group,
    _terminate_process_group,
)
from .git_inspection import (
    _parse_shortstat,
    detect_worktree_info,
    get_git_changes,
    get_git_head,
    list_git_worktrees,
    snapshot_git_state,
)
from .telemetry import (
    ANSI_ESCAPE,
    _encode_claude_project_dir,
    _extract_activity_from_assistant_message,
    clean_output,
    extract_actual_model,
    format_delivery_report,
    format_metrics,
    is_free_or_local_model,
    parse_stream_event,
    recover_session_telemetry,
    truncate_error,
)

EXIT_SETUP_REQUIRED = 2


TOOL_PRESETS = {
    "coding": "Bash,Edit,Read,Write,Grep,Glob",
    "readonly": "Read,Grep,Glob",
}

PERMISSION_MODES = [
    "bypassPermissions",
    "acceptEdits",
    "default",
    "plan",
    "dontAsk",
    "auto",
]

DELEGATION_MODES = ["proactive", "ask-first", "explicit-only"]



def run_subprocess_streaming(cmd, cwd, timeout=None, on_line=None, on_start=None):
    """Launch cmd in its own process group, streaming stdout lines while avoiding pipe deadlocks."""
    env = os.environ.copy()
    env.pop("TMUX", None)
    env.pop("TMUX_PANE", None)
    effective_timeout = timeout if (timeout is not None and timeout > 0) else None
    popen_kwargs = dict(
        cwd=cwd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        bufsize=1,
        env=env,
    )
    if os.name != "nt":
        popen_kwargs["start_new_session"] = True

    proc = subprocess.Popen(cmd, **popen_kwargs)
    if on_start is not None:
        try:
            on_start(proc.pid)
        except Exception:
            pass

    stdout_chunks = []
    stderr_chunks = []

    def _read_stdout():
        try:
            for line in iter(proc.stdout.readline, ""):
                stdout_chunks.append(line)
                if on_line is not None:
                    try:
                        on_line(line)
                    except Exception:
                        pass
        finally:
            try:
                proc.stdout.close()
            except Exception:
                pass

    def _read_stderr():
        try:
            for line in iter(proc.stderr.readline, ""):
                stderr_chunks.append(line)
        finally:
            try:
                proc.stderr.close()
            except Exception:
                pass

    t_out = threading.Thread(target=_read_stdout, daemon=True)
    t_err = threading.Thread(target=_read_stderr, daemon=True)
    t_out.start()
    t_err.start()
    threads = [t_out, t_err]

    timed_out = False
    try:
        proc.wait(timeout=effective_timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        _terminate_process_group(proc, threads, grace_sec=3.0)
    except KeyboardInterrupt:
        _terminate_process_group(proc, threads, grace_sec=2.0)
        raise

    t_out.join(timeout=5)
    t_err.join(timeout=5)

    stdout_text = "".join(stdout_chunks)
    stderr_text = "".join(stderr_chunks)
    if timed_out:
        timeout_note = f"\n[claude-subagent] Timed out after {timeout}s; terminated subprocess group."
        return -1, stdout_text, stderr_text + timeout_note
    return proc.returncode, stdout_text, stderr_text


def run_subprocess_safely(cmd, cwd, timeout=None):
    """Launch cmd in its own process group; strip TMUX so tmux hooks never fire for headless runs."""
    return run_subprocess_streaming(cmd, cwd, timeout=timeout)


# ---------------------------------------------------------------------------
# Command Construction & Role/Prompt Helpers
# ---------------------------------------------------------------------------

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
    eff_tools = allowed_tools
    if readonly and not eff_tools:
        eff_tools = "readonly"

    if role:
        norm_role = role.strip().lower()
        role_map = {
            "research": ("workflow-researcher", "readonly"),
            "review": ("workflow-reviewer", "readonly"),
            "implement": ("workflow-implementer", None),
        }
        if norm_role in role_map:
            agent_name, fallback_tools = role_map[norm_role]
            agent_file = os.path.expanduser(f"~/.claude/agents/{agent_name}.md")
            if not eff_agent and os.path.isfile(agent_file):
                eff_agent = agent_name
            elif not eff_tools and fallback_tools:
                eff_tools = fallback_tools

    return eff_agent, eff_tools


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
    crouter_usable = bool(
        resolved_crouter and os.path.exists(resolved_crouter) and os.access(resolved_crouter, os.X_OK)
    )
    norm_backend = (backend or "").strip().lower()
    norm_provider = (provider or "").strip()

    claude_args = [
        "-p",
        prompt,
        "--output-format",
        output_format or "stream-json",
    ]
    if (output_format or "stream-json") == "stream-json":
        claude_args.append("--verbose")

    claude_args.extend(["--permission-mode", permission_mode or "bypassPermissions"])
    claude_args.append("--chrome" if chrome else "--no-chrome")

    if bare:
        claude_args.append("--bare")

    if strict_mcp:
        claude_args.append("--strict-mcp-config")

    if mcp_configs:
        for cfg in mcp_configs:
            if cfg and str(cfg).strip():
                claude_args.extend(["--mcp-config", str(cfg).strip()])

    if allowed_tools:
        resolved_tools = TOOL_PRESETS.get(allowed_tools.strip().lower(), allowed_tools.strip())
        claude_args.extend(["--tools", resolved_tools])

    if disallowed_tools:
        claude_args.extend(["--disallowedTools", disallowed_tools.strip()])

    if agent:
        claude_args.extend(["--agent", agent.strip()])

    if effort:
        claude_args.extend(["--effort", effort.strip()])

    if title and title.strip():
        claude_args.extend(["-n", title.strip()])

    if add_dirs:
        for d in add_dirs:
            if d and d.strip():
                claude_args.extend(["--add-dir", os.path.abspath(d.strip())])

    if append_system_prompt:
        claude_args.extend(["--append-system-prompt", append_system_prompt])

    if fallback_model and str(fallback_model).strip():
        claude_args.extend(["--fallback-model", str(fallback_model).strip()])

    if json_schema and str(json_schema).strip():
        claude_args.extend(["--json-schema", str(json_schema).strip()])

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

    if budget is not None and str(budget).strip():
        claude_args.extend(["--max-budget-usd", str(budget).strip()])

    if extra_claude_args:
        claude_args.extend(extra_claude_args)

    want_native = norm_backend == "native" or norm_provider == "claude"
    use_crouter = crouter_usable and not want_native

    if norm_backend == "crouter" and not crouter_usable:
        raise ValueError(
            "Configured backend is 'crouter', but `crouter` was not found in PATH (or CLAUDE_SUBAGENT_CROUTER). "
            "Install crouter or re-run `claude-subagent setup --backend native --provider claude`."
        )

    if use_crouter:
        if norm_provider in ("", "default", "auto", "native"):
            cmd = [resolved_crouter, "run"]
            if model:
                cmd.extend(["--once", "--model", model])
            cmd.append("--")
            return cmd + claude_args

        cmd = [resolved_crouter, norm_provider, "--once"]
        if model:
            cmd.extend(["--model", model])
        cmd.append("--")
        return cmd + claude_args

    # Direct Claude CLI execution
    if norm_provider not in ("", "default", "auto", "native", "claude"):
        raise ValueError(
            f"--provider '{norm_provider}' requires `crouter` in PATH (or CLAUDE_SUBAGENT_CROUTER). "
            "Omit --provider or pass --provider claude to run native Claude Code directly."
        )
    resolved_claude = find_claude() if claude_path is None else claude_path
    cmd = [resolved_claude]
    if model:
        claude_args.extend(["--model", model])
    return cmd + claude_args


# ---------------------------------------------------------------------------
# Core Subagent Execution
# ---------------------------------------------------------------------------

def _emit_stderr(msg: str, quiet: bool = False):
    if quiet:
        return
    try:
        sys.stderr.write(msg.rstrip() + "\n")
        sys.stderr.flush()
    except Exception:
        pass


def execute_subagent(
    prompt: str,
    cwd: str = None,
    resume: str = None,
    continue_session: bool = False,
    worktree: str = None,
    model: str = None,
    provider: str = None,
    budget: float = None,
    timeout: int = None,
    bare: bool = False,
    strict_mcp: bool = False,
    with_mcp: bool = False,
    mcp_configs: list = None,
    chrome: bool = False,
    allowed_tools: str = None,
    disallowed_tools: str = None,
    agent: str = None,
    role: str = None,
    readonly: bool = False,
    effort: str = None,
    title: str = None,
    add_dirs: list = None,
    append_system_prompt: str = None,
    permission_mode: str = None,
    allow_unconfigured: bool = False,
    max_output_chars: int = None,
    raw_json: bool = False,
    json_output: bool = False,
    dry_run: bool = False,
    quiet: bool = False,
    fork_session: bool = False,
    fallback_model: str = None,
    json_schema: str = None,
    ephemeral: bool = False,
    extra_claude_args: list = None,
) -> tuple:
    """Execute Claude subagent and return (exit_code: int, output_text: str)."""
    def error_result(message: str, text: str = None) -> tuple:
        if json_output:
            payload = {"ok": False, "status": "error", "exitCode": 1, "error": message}
            return 1, json.dumps(payload, indent=2, ensure_ascii=False)
        return 1, message if text is None else text

    target_cwd = os.path.realpath(cwd or os.getcwd())
    if not os.path.isdir(target_cwd):
        msg = f"Error: Target directory does not exist or is not a directory: {target_cwd}"
        return error_result(msg)

    prompt = resolve_prompt_input(prompt)
    if not prompt or not prompt.strip():
        msg = "Error: Prompt is empty."
        return error_result(msg)

    eff_agent, eff_allowed_tools = _resolve_role_defaults(
        role=role, agent=agent, allowed_tools=allowed_tools, readonly=readonly
    )

    config = load_config()
    try:
        eff_backend, eff_provider, eff_model, cfg_perm, route_source = resolve_effective_route(
            config=config,
            cli_provider=provider,
            cli_model=model,
            agent=eff_agent,
            allow_unconfigured=allow_unconfigured,
        )
    except RuntimeError as e:
        if str(e) == "SETUP_REQUIRED":
            env_info = discover_environment()
            if json_output:
                return EXIT_SETUP_REQUIRED, json.dumps(
                    {
                        "ok": False,
                        "status": "setup_required",
                        "exitCode": EXIT_SETUP_REQUIRED,
                        "discovery": env_info,
                        "error": "SETUP_REQUIRED: Run `claude-subagent setup --discover` and persist a default route.",
                    },
                    indent=2,
                    ensure_ascii=False,
                )
            return EXIT_SETUP_REQUIRED, format_setup_required_message(env_info)
        return 1, f"Error: {e}"
    except ValueError as e:
        return error_result(str(e), f"Error: {e}")

    eff_permission_mode = permission_mode or cfg_perm or "bypassPermissions"
    policies = (config or {}).get("policies") or {}

    if with_mcp:
        eff_strict_mcp = False
    elif strict_mcp:
        eff_strict_mcp = True
    elif mcp_configs:
        eff_strict_mcp = True
    else:
        eff_strict_mcp = bool(policies.get("strictMcp", True))

    resolved_schema = resolve_json_schema_input(json_schema) if json_schema else None

    target_session_uuid = None
    target_numeric_id = None
    target_title = None
    prior_worktree_path = None

    if resume:
        entry = resolve_session_entry(target_cwd, resume)
        if not entry:
            sessions_hint = get_sessions_text(target_cwd)
            err = f"Error: Could not find session '{resume}' in {target_cwd}.\n\n{sessions_hint}"
            return error_result(err)
        target_session_uuid = entry["session_id"]
        target_numeric_id = entry.get("id")
        target_title = entry.get("title")
        prior_worktree_path = entry.get("worktree_path")
    elif continue_session:
        entry = resolve_session_entry(target_cwd, "latest")
        if entry:
            target_session_uuid = entry["session_id"]
            target_numeric_id = entry.get("id")
            target_title = entry.get("title")
            prior_worktree_path = entry.get("worktree_path")

    if fork_session:
        target_numeric_id = None

    is_new_session = not (target_session_uuid or continue_session)
    pre_session_uuid = None if (not is_new_session or ephemeral) else str(uuid.uuid4())
    output_format = "json" if raw_json else "stream-json"

    try:
        cmd = build_command(
            prompt=prompt,
            backend=eff_backend,
            provider=eff_provider,
            model=eff_model,
            resume_uuid=target_session_uuid,
            continue_session=continue_session,
            session_id=pre_session_uuid,
            worktree=worktree,
            budget=budget,
            bare=bare,
            strict_mcp=eff_strict_mcp,
            allowed_tools=eff_allowed_tools,
            disallowed_tools=disallowed_tools,
            agent=eff_agent,
            effort=effort,
            title=title,
            add_dirs=add_dirs,
            append_system_prompt=append_system_prompt,
            permission_mode=eff_permission_mode,
            output_format=output_format,
            chrome=chrome,
            mcp_configs=mcp_configs,
            fork_session=fork_session,
            fallback_model=fallback_model,
            json_schema=resolved_schema,
            no_session_persistence=ephemeral,
            extra_claude_args=extra_claude_args,
        )
    except ValueError as e:
        return error_result(str(e), f"Error: {e}")

    if dry_run:
        return 0, json.dumps(
            {
                "cwd": target_cwd,
                "routeSource": route_source,
                "backend": eff_backend,
                "provider": eff_provider,
                "model": eff_model,
                "agent": eff_agent,
                "allowedTools": eff_allowed_tools,
                "permissionMode": eff_permission_mode,
                "strictMcp": eff_strict_mcp,
                "chrome": chrome,
                "ephemeral": ephemeral,
                "forkSession": fork_session,
                "sessionId": target_session_uuid or pre_session_uuid,
                "command": cmd,
                "shell": " ".join(shlex.quote(x) for x in cmd),
            },
            indent=2,
            ensure_ascii=False,
        )

    base_head = get_git_head(target_cwd)
    is_git_repo = base_head is not None
    pre_worktrees = list_git_worktrees(target_cwd) if (is_git_repo and worktree) else []
    active_prior_wt = prior_worktree_path if (prior_worktree_path and os.path.isdir(prior_worktree_path)) else None
    git_snap_dir = active_prior_wt or target_cwd
    wt_base_head = get_git_head(active_prior_wt) if active_prior_wt else base_head
    pre_git_snap = None if (not is_git_repo or worktree) else snapshot_git_state(git_snap_dir)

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
                target_cwd,
                provisional_uuid,
                prompt,
                initial_model_label,
                existing_id=target_numeric_id,
                custom_title=title,
                worktree_path=active_prior_wt,
                run_token=run_token,
            )
        except SessionBusyError as error:
            return error_result(str(error))

    live_state = {
        "session_id": provisional_uuid,
        "model": None,
        "turns": 0,
        "last_activity": None,
        "last_text": None,
        "last_reported_activity": None,
    }
    started_at = time.monotonic()

    sess_tag = f"#{pre_reg_id}" if pre_reg_id else ("fork" if fork_session else "ephemeral")
    route_desc = f"{eff_provider or eff_backend}/{initial_model_label}"
    _emit_stderr(
        f"[claude-subagent] Session {sess_tag} (\"{pre_reg_title}\") started | route={route_desc} | cwd={target_cwd}",
        quiet=quiet,
    )

    def _on_stream_line(line: str):
        ev = parse_stream_event(line)
        if not ev:
            return
        if ev.get("session_id") and not live_state["session_id"]:
            live_state["session_id"] = ev.get("session_id")
        etype = ev.get("type")
        if etype == "system" and ev.get("subtype") == "init":
            if ev.get("model"):
                live_state["model"] = ev.get("model")
        elif etype == "assistant":
            live_state["turns"] += 1
            msg_model, msg_act, msg_txt = _extract_activity_from_assistant_message(ev.get("message"))
            if msg_model:
                live_state["model"] = msg_model
            if msg_txt:
                live_state["last_text"] = msg_txt
            if msg_act:
                live_state["last_activity"] = msg_act
                if msg_act != live_state["last_reported_activity"]:
                    live_state["last_reported_activity"] = msg_act
                    dt = time.monotonic() - started_at
                    _emit_stderr(
                        f"[claude-subagent {sess_tag} +{dt:.1f}s · turn {live_state['turns']}] {msg_act}",
                        quiet=quiet,
                    )
        elif etype == "result":
            if ev.get("session_id"):
                live_state["session_id"] = ev.get("session_id")

    def _on_start(pid: int):
        if pre_reg_id is not None:
            update_session_pid(target_cwd, pre_reg_id, pid, run_token=run_token)

    finalized = False
    try:
        try:
            returncode, stdout, stderr = run_subprocess_streaming(
                cmd,
                target_cwd,
                timeout=timeout,
                on_line=_on_stream_line if output_format == "stream-json" else None,
                on_start=_on_start,
            )
        except FileNotFoundError as e:
            if pre_reg_id is not None and provisional_uuid:
                finalize_session(
                    target_cwd,
                    provisional_uuid,
                    prompt,
                    initial_model_label,
                    status="failed",
                    existing_id=pre_reg_id,
                    custom_title=title,
                    worktree_path=active_prior_wt,
                    last_activity=f"Launch error: {e}",
                    run_token=run_token,
                )
                finalized = True
            err = f"Error launching Claude subagent: {e}"
            return error_result(err)
        elapsed_sec = time.monotonic() - started_at

        payload = clean_output(stdout)

        new_wt_path, new_wt_branch = detect_worktree_info(target_cwd, worktree, pre_worktrees, payload) if is_git_repo else (None, None)
        worktree_path = new_wt_path or active_prior_wt
        worktree_branch = new_wt_branch
        if worktree_path and not worktree_branch and is_git_repo:
            wt_entries = list_git_worktrees(target_cwd)
            real_wt = os.path.realpath(worktree_path)
            worktree_branch = next(
                (w.get("branch") for w in wt_entries if os.path.realpath(w["path"]) == real_wt),
                None,
            )

        git_inspect_dir = worktree_path or target_cwd
        if is_git_repo:
            git_summary, git_files = get_git_changes(
                git_inspect_dir,
                base_head=wt_base_head if (active_prior_wt and not new_wt_path) else base_head,
                pre_snapshot=None if new_wt_path else pre_git_snap,
            )
        else:
            git_summary, git_files = "", []

        success = returncode == 0 and payload is not None and not payload.get("is_error")
        status_label = "SUCCESS" if success else "FAILED"
        final_status = "completed" if success else ("interrupted" if returncode == -1 else "failed")

        candidate_uuid = (
            (payload.get("session_id") if payload else None)
            or live_state.get("session_id")
            or target_session_uuid
            or pre_session_uuid
        )
        recovered = {}
        if payload is None and candidate_uuid:
            recovered = recover_session_telemetry(git_inspect_dir, candidate_uuid)
            if not recovered and git_inspect_dir != target_cwd:
                recovered = recover_session_telemetry(target_cwd, candidate_uuid)

        model_fallback = (
            live_state.get("model")
            or recovered.get("model")
            or eff_model
            or cfg_default_model
            or eff_provider
            or "default"
        )
        actual_model = extract_actual_model(payload, model_fallback)
        last_activity = live_state.get("last_activity") or recovered.get("last_activity")
        effective_turns = live_state.get("turns") or recovered.get("num_turns")

        if payload:
            result_text = payload.get("result", "")
            if not result_text and live_state.get("last_text"):
                result_text = live_state["last_text"]
        else:
            result_text = live_state.get("last_text") or stdout.strip() or stderr.strip()

        should_record = not ephemeral and bool(
            (payload and payload.get("session_id"))
            or live_state.get("session_id")
            or target_session_uuid
            or recovered.get("exists")
            or pre_reg_id is not None
        )
        session_uuid = candidate_uuid if should_record else None
        if should_record and session_uuid:
            numeric_id, resolved_title = finalize_session(
                target_cwd,
                session_uuid,
                prompt,
                actual_model,
                status=final_status,
                existing_id=pre_reg_id if pre_reg_id is not None else target_numeric_id,
                custom_title=title,
                worktree_path=worktree_path,
                last_activity=last_activity,
                run_token=run_token,
            )
            finalized = True
            persisted = resolve_session_entry(target_cwd, str(numeric_id))
            if (persisted and persisted.get("status") == "stopped"
                    and (run_token is None or persisted.get("run_token") == run_token)):
                final_status = "stopped"
        else:
            numeric_id, resolved_title = None, make_title(prompt, title) if title else (target_title or "Ephemeral")

        _emit_stderr(
            f"[claude-subagent] Session {f'#{numeric_id}' if numeric_id else 'ephemeral'} finished: "
            f"{final_status} ({elapsed_sec:.1f}s)",
            quiet=quiet,
        )

        if raw_json:
            if payload:
                return (0 if returncode == 0 else 1), json.dumps(payload, indent=2, ensure_ascii=False)
            return (0 if returncode == 0 else 1), stdout

        if payload and payload.get("is_error") and payload.get("result"):
            error_blob = str(payload.get("result"))
            if stderr and stderr.strip():
                error_blob += "\n" + stderr.strip()
        else:
            error_blob = stderr or stdout

        if json_output:
            duration_ms = payload.get("duration_ms") if isinstance(payload, dict) else None
            num_turns = (payload.get("num_turns") if isinstance(payload, dict) else None) or effective_turns
            cost = payload.get("total_cost_usd") if isinstance(payload, dict) else None
            envelope = {
                "ok": success,
                "status": "success" if success else final_status,
                "exitCode": 0 if success else 1,
                "session": {
                    "id": numeric_id,
                    "uuid": session_uuid,
                    "title": resolved_title or target_title or "",
                    "cwd": target_cwd,
                    "worktreePath": worktree_path,
                    "worktreeBranch": worktree_branch,
                },
                "route": {
                    "source": route_source,
                    "backend": eff_backend,
                    "provider": eff_provider,
                    "model": actual_model,
                    "strictMcp": eff_strict_mcp,
                    "chrome": chrome,
                },
                "metrics": {
                    "elapsedSec": round(elapsed_sec, 2),
                    "durationMs": duration_ms,
                    "turns": num_turns,
                    "costUsd": None if is_free_or_local_model(actual_model, eff_provider) else cost,
                    "isFreeOrLocal": is_free_or_local_model(actual_model, eff_provider),
                },
                "git": {
                    "summary": git_summary,
                    "files": [{"status": sc, "path": p} for sc, p in git_files],
                },
                "report": format_delivery_report(result_text, max_chars=max_output_chars) if success else "",
                "lastActivity": last_activity,
                "error": None if success else truncate_error(error_blob),
            }
            return (0 if success else 1), json.dumps(envelope, indent=2, ensure_ascii=False)

        lines = []
        display_title = resolved_title or target_title or ""
        session_label = f"#{numeric_id} (\"{display_title}\")" if numeric_id else (f"\"{display_title}\"" if display_title else "")
        session_str = f" Session {session_label} |" if session_label else ""
        metrics_str = format_metrics(
            payload,
            elapsed_sec,
            actual_model=actual_model,
            provider=eff_provider,
            recovered_turns=effective_turns,
        )
        metrics_suffix = f" | {metrics_str}" if metrics_str else ""
        lines.append(f"### [Claude Subagent: {status_label}]{session_str} Model: `{actual_model}`{metrics_suffix}")

        if worktree_path:
            branch_part = f" (branch: `{worktree_branch}`)" if worktree_branch else ""
            lines.append(f"**Worktree:** `{worktree_path}`{branch_part}")

        if git_summary:
            lines.append(f"**Git Changes:** {git_summary}")
            if git_files:
                for status_code, path in git_files[:15]:
                    lines.append(f"  * `{status_code}` {path}")
                if len(git_files) > 15:
                    lines.append(f"  * ... and {len(git_files) - 15} more files")
            lines.append("")

        if not success:
            if last_activity:
                lines.append(f"**Last Activity Before Interruption:** {last_activity}")
            if numeric_id:
                cwd_hint = f"-C {shlex.quote(target_cwd)} " if target_cwd != os.path.realpath(os.getcwd()) else ""
                lines.append(
                    f"**Resume:** `claude-subagent send {numeric_id} {cwd_hint}\"Continue from where you stopped.\"`"
                )
            lines.append("**Error (Actionable Details):**")
            lines.append(truncate_error(error_blob))
        else:
            lines.append("**Subagent Delivery & Review Report:**")
            lines.append(format_delivery_report(result_text, max_chars=max_output_chars))

        return (0 if success else 1), "\n".join(lines)
    finally:
        if not finalized and pre_reg_id is not None and provisional_uuid:
            try:
                finalize_session(
                    target_cwd,
                    provisional_uuid,
                    prompt,
                    live_state.get("model") or initial_model_label,
                    status="interrupted",
                    existing_id=pre_reg_id,
                    custom_title=title,
                    worktree_path=active_prior_wt,
                    last_activity=live_state.get("last_activity"),
                    run_token=run_token,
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
        name, rhs = raw.split("=", 1)
        name = name.strip()
        rhs = rhs.strip()
        if not name or not rhs:
            raise ValueError(f"Invalid --scenario '{raw}'. Expected format: name=provider:model")
        if ":" in rhs:
            prov, mod = rhs.split(":", 1)
            prov, mod = prov.strip(), mod.strip()
        else:
            prov, mod = rhs, None
        out[name] = {
            "backend": "native" if prov == "claude" else "crouter",
            "provider": prov,
            "model": mod,
        }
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
    parser.add_argument(
        "--scenario", action="append", default=None,
        help="Optional per-agent/scenario route override as name=provider:model (repeatable)"
    )
    parser.add_argument("--note", default=None, help="Optional human note recorded in config")
    parser.add_argument("--strict-mcp-default", dest="strict_mcp_default", action="store_true", default=None, help="Default to --strict-mcp-config for fast headless starts (default: true)")
    parser.add_argument("--with-mcp-default", dest="strict_mcp_default", action="store_false", help="Default to loading global MCP servers on headless runs")
    parser.add_argument("--replace", action="store_true", help="Replace existing configuration instead of merging partial flags")

    args = parser.parse_args(argv)
    env_info = discover_environment()

    if args.discover:
        if args.as_json:
            print(json.dumps(env_info, indent=2, ensure_ascii=False))
        else:
            print(format_discovery_report(env_info))
        return 0

    has_write_flags = any(
        x is not None
        for x in (
            args.backend,
            args.provider,
            args.model,
            args.delegation_mode,
            args.permission_mode,
            args.usage_policy,
            args.scenario,
            args.note,
            args.strict_mcp_default,
        )
    )

    if not has_write_flags:
        if not sys.stdin.isatty():
            if args.as_json:
                print(json.dumps(env_info, indent=2, ensure_ascii=False))
            else:
                print(format_setup_required_message(env_info))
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
        cfg = build_config_payload(
            backend=backend,
            provider=provider,
            model=model,
            delegation_mode=delegation_mode,
            usage_policy=usage_policy,
        )
        path = save_config(cfg)
        print(f"\nSaved persistent configuration to: {path}")
        return 0

    existing = {} if args.replace else (load_config() or {})
    existing_route = existing.get("defaultRoute") or {}
    existing_pol = existing.get("policies") or {}
    existing_scenarios = existing_pol.get("scenarioOverrides") or {}
    try:
        scenarios = _parse_scenario_args(args.scenario, existing=existing_scenarios)
    except ValueError as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1

    eff_provider = args.provider if args.provider is not None else existing_route.get("provider")
    eff_model = args.model if args.model is not None else existing_route.get("model")
    eff_note = args.note if args.note is not None else existing_route.get("note")

    resolved_backend = args.backend
    if not resolved_backend:
        if args.provider == "claude":
            resolved_backend = "native"
        elif args.provider:
            resolved_backend = "crouter"
        elif existing_route.get("backend"):
            resolved_backend = existing_route.get("backend")
        else:
            resolved_backend = "crouter" if env_info["crouter"]["installed"] else "native"

    eff_delegation = args.delegation_mode if args.delegation_mode is not None else existing_pol.get("delegationMode", "proactive")
    eff_permission = args.permission_mode if args.permission_mode is not None else existing_pol.get("permissionMode", "bypassPermissions")
    eff_usage_policy = args.usage_policy if args.usage_policy is not None else existing_pol.get("usagePolicy", "")
    eff_strict_mcp = args.strict_mcp_default if args.strict_mcp_default is not None else existing_pol.get("strictMcp", True)

    cfg = build_config_payload(
        backend=resolved_backend,
        provider=eff_provider,
        model=eff_model,
        delegation_mode=eff_delegation,
        usage_policy=eff_usage_policy,
        scenario_overrides=scenarios,
        permission_mode=eff_permission,
        note=eff_note,
        strict_mcp=eff_strict_mcp,
    )
    path = save_config(cfg)
    if args.as_json:
        print(json.dumps({"configPath": path, "config": cfg}, indent=2, ensure_ascii=False))
    else:
        print(f"Saved persistent configuration to: {path}")
        print(json.dumps(cfg, indent=2, ensure_ascii=False))
    return 0


def handle_config(argv: list) -> int:
    parser = argparse.ArgumentParser(
        prog="claude-subagent config",
        description="Inspect or reset persistent claude-subagent configuration.",
    )
    parser.add_argument("action", choices=["show", "path", "reset"], help="Config action")
    args = parser.parse_args(argv)

    if args.action == "path":
        print(get_config_path())
        return 0

    if args.action == "reset":
        removed = reset_config()
        print("Reset persistent configuration." if removed else "No configuration file existed.")
        return 0

    cfg = load_config()
    if cfg is None:
        print(f"Not configured yet (expected path: {get_config_path()}). Run `claude-subagent setup --discover`.")
        return EXIT_SETUP_REQUIRED
    print(json.dumps(cfg, indent=2, ensure_ascii=False))
    return 0


def handle_models(argv: list) -> int:
    parser = argparse.ArgumentParser(
        prog="claude-subagent models",
        description="List saved default route, native Claude aliases, and configured crouter provider models.",
    )
    parser.add_argument("--json", dest="as_json", action="store_true", help="Output machine-readable JSON")
    args = parser.parse_args(argv)

    env_info = discover_environment()
    cfg = env_info.get("config") or {}
    default_route = cfg.get("defaultRoute")
    payload = {
        "configured": env_info["configured"],
        "defaultRoute": default_route,
        "nativeAliases": list(NATIVE_CLAUDE_MODEL_ALIASES),
        "claudeAvailable": env_info["claude"]["available"],
        "crouter": env_info["crouter"],
        "agents": env_info["agents"],
    }
    if args.as_json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return 0

    lines = ["### Available Subagent Models & Routes"]
    if default_route:
        lines.append(
            f"- **Saved Default**: `{default_route.get('backend')}` / "
            f"`{default_route.get('provider') or 'auto'}` / `{default_route.get('model') or 'provider-default'}`"
        )
    else:
        lines.append("- **Saved Default**: not configured yet (`claude-subagent setup --discover`)")

    lines.append(f"- **Native Claude Aliases** (`-m sonnet|opus|haiku|fable` auto-routes to native `claude`): {', '.join(f'`{a}`' for a in NATIVE_CLAUDE_MODEL_ALIASES)}")

    cr = env_info["crouter"]
    if cr["installed"] and cr["providers"]:
        lines.append("- **Configured `crouter` Providers** (`--provider <p> [-m <model>]`):")
        for p in cr["providers"]:
            lines.append(f"  - `{p['provider']}` ({p['status']}, auth={p['auth']}) → `{p['defaultModel']}`")
    else:
        lines.append("- **crouter**: not installed or no providers configured")

    lines.append("")
    lines.append("Usage: `claude-subagent -m <model> \"<task>\"` or `claude-subagent --provider <p> -m <model> \"<task>\"`")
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

    target_cwd = os.path.realpath(args.cwd or os.getcwd())
    env_info = discover_environment()
    cfg = env_info.get("config")
    sessions = get_sessions_data(target_cwd) if os.path.isdir(target_cwd) else []

    running_count = sum(1 for s in sessions if s.get("effective_status") == "running")
    interrupted_count = sum(1 for s in sessions if s.get("effective_status") == "interrupted")

    policies = (cfg or {}).get("policies") or {}
    default_route = (cfg or {}).get("defaultRoute") or {}
    report = {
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
    }

    if args.as_json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
        return 0

    lines = [
        f"### claude-subagent Doctor (`v{__version__}`)",
        format_discovery_report(env_info),
    ]
    if cfg:
        lines.append(
            f"- **Default Route**: `{default_route.get('backend')}` / "
            f"`{default_route.get('provider') or 'auto'}` / `{default_route.get('model') or 'provider-default'}`"
        )
        lines.append(
            f"- **Headless Defaults**: `strictMcp={policies.get('strictMcp', True)}`, "
            f"`permissionMode={policies.get('permissionMode', 'bypassPermissions')}`, "
            f"`delegationMode={policies.get('delegationMode', 'proactive')}`"
        )
        if policies.get("usagePolicy"):
            lines.append(f"- **Usage Policy**: {policies['usagePolicy']}")
    else:
        lines.append("- **Next Step**: Run `claude-subagent setup --discover` and persist a default route.")

    lines.append(
        f"- **Workspace Sessions** (`{target_cwd}`): {len(sessions)} total "
        f"(running: {running_count}, interrupted: {interrupted_count})"
    )
    print("\n".join(lines))
    return 0


def handle_sessions(argv: list) -> int:
    parser = argparse.ArgumentParser(
        prog="claude-subagent sessions",
        description="Inspect, show details, stop, delete, or clear workspace-bound subagent sessions.",
    )
    parser.add_argument(
        "action", nargs="?", default="list",
        choices=["list", "show", "stop", "delete", "clear"],
        help="Session action (default: list)"
    )
    parser.add_argument("target", nargs="?", default=None, help="Session #id or UUID for show/stop/delete")
    parser.add_argument("-C", "--cwd", "--workspace", dest="cwd", default=os.getcwd(), help="Target workspace directory")
    parser.add_argument("--all", dest="show_all", action="store_true", help="List sessions across all tracked workspaces")
    parser.add_argument("--json", dest="as_json", action="store_true", help="Output machine-readable JSON")
    args = parser.parse_args(argv)

    target_cwd = os.path.realpath(args.cwd or os.getcwd())

    if args.action == "list":
        sessions = list_all_sessions() if args.show_all else get_sessions_data(target_cwd)
        if args.as_json:
            print(
                json.dumps(
                    {
                        "cwd": None if args.show_all else target_cwd,
                        "all": args.show_all,
                        "registryPath": None if args.show_all else get_registry_path(target_cwd),
                        "sessions": sessions,
                    },
                    indent=2,
                    ensure_ascii=False,
                )
            )
            return 0
        list_sessions(target_cwd, show_all=args.show_all)
        return 0

    if args.action == "show":
        if not args.target:
            msg = "Error: `sessions show` requires a session ID (e.g. `1`, `#1`, or `latest`)."
            if args.as_json:
                print(json.dumps({"ok": False, "error": msg}, indent=2, ensure_ascii=False))
            else:
                print(msg, file=sys.stderr)
            return 1
        entry = resolve_session_entry(target_cwd, args.target)
        if not entry:
            msg = f"Session '{args.target}' not found in workspace: {target_cwd}"
            if args.as_json:
                print(json.dumps({"ok": False, "error": msg}, indent=2, ensure_ascii=False))
            else:
                print(msg, file=sys.stderr)
            return 1

        enriched = next(
            (s for s in get_sessions_data(target_cwd) if s.get("id") == entry.get("id")),
            _enrich_session_entry(entry, workspace_cwd=target_cwd),
        )
        wt = enriched.get("worktree_path")
        rec = {}
        if wt and os.path.isdir(wt):
            rec = recover_session_telemetry(wt, enriched.get("session_id"))
        if not rec:
            rec = recover_session_telemetry(target_cwd, enriched.get("session_id"))
        enriched["transcript"] = rec

        if args.as_json:
            print(json.dumps({"ok": True, "cwd": target_cwd, "session": enriched}, indent=2, ensure_ascii=False))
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
            msg = "Error: `stop` requires a session ID (e.g. `1` or `latest`)."
            if args.as_json:
                print(json.dumps({"ok": False, "error": msg}, indent=2, ensure_ascii=False))
            else:
                print(msg, file=sys.stderr)
            return 1
        res = stop_session(target_cwd, args.target)
        if args.as_json:
            print(json.dumps(res, indent=2, ensure_ascii=False))
            return 0 if res.get("ok") else 1
        if res.get("ok"):
            verb = "Stopped running" if res.get("wasRunning") else "Session already idle"
            print(f"{verb}: #{res['id']} (status: {res['status']})")
            return 0
        print(res.get("error"), file=sys.stderr)
        return 1

    if args.action == "delete":
        if not args.target:
            msg = "Error: `sessions delete` requires a session ID."
            if args.as_json:
                print(json.dumps({"ok": False, "error": msg}, indent=2, ensure_ascii=False))
            else:
                print(msg, file=sys.stderr)
            return 1
        entry = resolve_session_entry(target_cwd, args.target)
        if entry and entry.get("status") == "running":
            pid = entry.get("pid")
            msg = None
            if type(pid) is not int or pid <= 0:
                msg = f"Session #{entry['id']} has no registered valid PID; record preserved"
            elif (_is_pid_alive(pid) or _pgid_alive(pid)) and not _terminate_pid_group(pid, grace_sec=2.0):
                msg = f"Session #{entry['id']} process group did not terminate; record preserved"
            if msg:
                if args.as_json:
                    print(json.dumps({
                        "ok": False, "cwd": target_cwd, "target": args.target,
                        "terminated": False, "error": msg,
                    }, indent=2, ensure_ascii=False))
                else:
                    print(msg, file=sys.stderr)
                return 1
        ok = bool(entry and delete_session(target_cwd, args.target, expected_entry=entry))
        if args.as_json:
            print(json.dumps({"ok": ok, "cwd": target_cwd, "target": args.target}, indent=2, ensure_ascii=False))
            return 0 if ok else 1
        if ok:
            print(f"Deleted session '{args.target}' for: {target_cwd}")
            return 0
        print(f"Session '{args.target}' not found or changed while deleting; current record preserved", file=sys.stderr)
        return 1

    removed = clear_sessions(target_cwd)
    if args.as_json:
        print(json.dumps({"ok": True, "cwd": target_cwd, "removed": removed}, indent=2, ensure_ascii=False))
    else:
        print(f"Cleared {removed} session(s) for: {target_cwd}")
    return 0


def _handle_target_verb(action: str, argv: list) -> int:
    """Handle top-level target verbs like `show <id>`, `stop <id>`, `rm <id>` regardless of flag order."""
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("-C", "--cwd", "--workspace", dest="cwd", default=os.getcwd())
    parser.add_argument("--json", dest="as_json", action="store_true")
    parser.add_argument("positionals", nargs="*")
    ns, _ = parser.parse_known_args(argv)

    cmd_argv = [action]
    if ns.positionals:
        cmd_argv.append(ns.positionals[0])
    cmd_argv.extend(["--cwd", ns.cwd])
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
    parser.add_argument(
        "positionals", nargs="*",
        help="Task prompt (positional shorthand for -p/--prompt)"
    )
    parser.add_argument(
        "-V", "--version", action="version", version=f"%(prog)s {__version__}",
    )
    parser.add_argument(
        "-p", "--prompt", default=None, help="Task prompt, file path, or '-' to read from stdin"
    )
    parser.add_argument(
        "-l", "--list", "--list-sessions", dest="list_sessions", action="store_true",
        help="List numbered subagent sessions for the target workspace"
    )
    parser.add_argument(
        "--delete-session", default=None,
        help="Remove a session entry by number (e.g. 1 or #1) or UUID"
    )
    parser.add_argument(
        "--clear-sessions", action="store_true",
        help="Clear all recorded session entries for the target workspace"
    )
    parser.add_argument(
        "--provider", default=None,
        help="One-shot provider override (bypasses persisted default; use 'claude' for native Anthropic)"
    )
    parser.add_argument(
        "-m", "--model", default=None,
        help="One-shot model override (auto-routes native sonnet/opus/haiku/fable/claude-*, else inherits default provider)"
    )
    parser.add_argument(
        "--fallback-model", default=None,
        help="Comma-separated fallback model(s) passed to Claude --fallback-model"
    )
    parser.add_argument(
        "--allow-unconfigured", action="store_true",
        help="Bypass the first-run setup gate for a one-off invocation"
    )
    parser.add_argument(
        "-C", "--cwd", "--workspace", dest="cwd", default=os.getcwd(),
        help="Target workspace directory (sessions #1, #2 bind to this folder)"
    )
    parser.add_argument(
        "-r", "--resume", default=None,
        help="Resume session by number (e.g. -r 1 or -r #2), or UUID"
    )
    parser.add_argument(
        "-c", "--continue-session", action="store_true",
        help="Continue the most recent session in the target workspace"
    )
    parser.add_argument(
        "--fork", "--fork-session", dest="fork_session", action="store_true",
        help="When used with -r, -c, or fork verb, branch into a new numbered session (--fork-session)"
    )
    parser.add_argument(
        "--ephemeral", "--no-session-persistence", dest="ephemeral", action="store_true",
        help="Skip saving session transcript and registry entry (--no-session-persistence)"
    )
    parser.add_argument(
        "-w", "--worktree", nargs="?", const=True, default=None,
        help="Create or use a git worktree for isolated execution (optional branch/worktree name)"
    )
    parser.add_argument(
        "-n", "--name", "--title", dest="title", default=None,
        help="Custom display title for this session (auto-derived from prompt if omitted)"
    )
    parser.add_argument(
        "--agent", default=None,
        help="Invoke a specific Claude Code agent definition (from ~/.claude/agents/ or .claude/agents/)"
    )
    parser.add_argument(
        "--role", choices=["research", "review", "implement"], default=None,
        help="Quick role preset (maps to workflow-researcher/reviewer/implementer or readonly fallback)"
    )
    parser.add_argument(
        "-R", "--readonly", action="store_true",
        help="Read-only shorthand (equivalent to --allowed-tools readonly)"
    )
    parser.add_argument(
        "--effort", default=None, choices=["low", "medium", "high", "xhigh", "max"],
        help="Reasoning effort level for this session"
    )
    parser.add_argument(
        "--permission-mode", default=None, choices=PERMISSION_MODES,
        help="Claude Code permission mode override (default from config or bypassPermissions)"
    )
    parser.add_argument(
        "--budget", default=None, help="Max budget in USD (e.g. 0.50)"
    )
    parser.add_argument(
        "--timeout", type=int, default=None,
        help="Optional command timeout in seconds (default: none / unlimited; pass 0 to disable)"
    )
    parser.add_argument(
        "--max-output-chars", type=int, default=None,
        help="Optional cap on delivery report length in chars (default: unlimited)"
    )
    parser.add_argument(
        "--allowed-tools", default=None,
        help="Optional comma-separated tool whitelist or preset ('coding', 'readonly')"
    )
    parser.add_argument(
        "--tools", default=None, help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--disallowed-tools", default=None,
        help="Optional comma-separated tools to deny (passed to --disallowedTools)"
    )
    parser.add_argument(
        "--add-dir", action="append", default=None,
        help="Additional directory to grant tool access to (repeatable)"
    )
    parser.add_argument(
        "--append-system-prompt", default=None,
        help="Append instructions to the default Claude Code system prompt"
    )
    parser.add_argument(
        "--json-schema", default=None,
        help="JSON Schema string or path to a schema file for structured output (--json-schema)"
    )
    parser.add_argument(
        "--bare", action="store_true",
        help="Minimal mode: pass native --bare (skips hooks, plugins, and settings)"
    )
    parser.add_argument(
        "--strict-mcp", "--strict-mcp-config", dest="strict_mcp", action="store_true",
        help="Skip external MCP servers via native --strict-mcp-config (enabled by default)"
    )
    parser.add_argument(
        "--with-mcp", action="store_true",
        help="Load global/project MCP servers instead of skipping them via --strict-mcp-config"
    )
    parser.add_argument(
        "--mcp-config", action="append", default=None,
        help="Load specific MCP config JSON file or string (repeatable, implies --strict-mcp-config)"
    )
    parser.add_argument(
        "--chrome", action="store_true",
        help="Enable Claude in Chrome integration (disabled via --no-chrome by default)"
    )
    parser.add_argument(
        "-q", "--quiet", action="store_true",
        help="Suppress live progress lines emitted to stderr"
    )
    parser.add_argument(
        "--json", dest="json_output", action="store_true",
        help="Emit structured machine-readable JSON delivery envelope to stdout"
    )
    parser.add_argument(
        "--raw-json", action="store_true", help="Print raw Claude JSON result payload instead of formatted report"
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="Print resolved route & command as JSON without invoking Claude"
    )
    return parser


def main(argv=None):
    raw_argv = list(sys.argv[1:] if argv is None else argv)

    verb = raw_argv[0] if raw_argv else None
    if verb == "setup":
        sys.exit(handle_setup(raw_argv[1:]))
    if verb == "config":
        sys.exit(handle_config(raw_argv[1:]))
    if verb == "models":
        sys.exit(handle_models(raw_argv[1:]))
    if verb == "doctor":
        sys.exit(handle_doctor(raw_argv[1:]))
    if verb == "sessions":
        sys.exit(handle_sessions(raw_argv[1:]))
    if verb in ("list", "ps"):
        sys.exit(handle_sessions(["list"] + raw_argv[1:]))
    if verb == "show":
        sys.exit(_handle_target_verb("show", raw_argv[1:]))
    if verb == "stop":
        sys.exit(_handle_target_verb("stop", raw_argv[1:]))
    if verb in ("rm", "close"):
        sys.exit(_handle_target_verb("delete", raw_argv[1:]))
    if verb == "clear":
        sys.exit(handle_sessions(["clear"] + raw_argv[1:]))

    sub_verb = None
    preset_resume = None
    if verb in ("run", "send", "reply", "followup", "resume", "fork"):
        sub_verb = verb
        raw_argv = raw_argv[1:]
        if sub_verb in ("send", "reply", "followup", "resume", "fork") and raw_argv and not raw_argv[0].startswith("-") and raw_argv[0] != "--":
            preset_resume = raw_argv[0]
            raw_argv = raw_argv[1:]

    extra_claude_args = None
    if "--" in raw_argv:
        sep_idx = raw_argv.index("--")
        cli_argv = raw_argv[:sep_idx]
        extra_claude_args = raw_argv[sep_idx + 1:]
    else:
        cli_argv = raw_argv

    parser = build_parser()
    args = parser.parse_args(cli_argv)

    if args.clear_sessions:
        removed = clear_sessions(args.cwd)
        if args.json_output:
            print(json.dumps({"ok": True, "cwd": os.path.realpath(args.cwd), "removed": removed}, indent=2, ensure_ascii=False))
        else:
            print(f"Cleared {removed} session(s) for: {os.path.realpath(args.cwd)}")
        sys.exit(0)

    if args.delete_session:
        ok = delete_session(args.cwd, args.delete_session)
        if args.json_output:
            print(json.dumps({"ok": ok, "cwd": os.path.realpath(args.cwd), "target": args.delete_session}, indent=2, ensure_ascii=False))
            sys.exit(0 if ok else 1)
        if ok:
            print(f"Deleted session '{args.delete_session}' for: {os.path.realpath(args.cwd)}")
            sys.exit(0)
        print(f"Session '{args.delete_session}' not found in: {os.path.realpath(args.cwd)}", file=sys.stderr)
        sys.exit(1)

    if args.list_sessions:
        if args.json_output:
            sys.exit(handle_sessions(["list", "--cwd", args.cwd, "--json"]))
        list_sessions(args.cwd)
        sys.exit(0)

    pos = list(args.positionals or [])
    if sub_verb in ("send", "reply", "followup", "resume", "fork") and not preset_resume and not args.resume and pos:
        preset_resume = pos.pop(0)

    eff_resume = args.resume or preset_resume
    eff_fork = args.fork_session or (sub_verb == "fork")

    if sub_verb in ("send", "reply", "followup", "resume", "fork") and not eff_resume and not args.continue_session:
        print(f"Error: `{sub_verb}` requires a session ID (e.g. `claude-subagent {sub_verb} 1 \"...\"`).", file=sys.stderr)
        sys.exit(1)

    eff_prompt = args.prompt or (" ".join(pos) if pos else None)
    eff_worktree = args.worktree

    if not eff_prompt and not sys.stdin.isatty():
        stdin_data = sys.stdin.read()
        if stdin_data and stdin_data.strip():
            eff_prompt = stdin_data

    # Smart `-w "<prompt>"` promotion when no separate prompt was passed
    if not eff_prompt and isinstance(eff_worktree, str) and (" " in eff_worktree or "\n" in eff_worktree or len(eff_worktree) > 40):
        eff_prompt = eff_worktree
        eff_worktree = True

    if not eff_prompt:
        if sub_verb in ("send", "reply", "followup", "resume", "fork"):
            print(f"Error: Missing message for `{sub_verb}`.", file=sys.stderr)
            sys.exit(1)
        parser.print_help()
        sys.exit(1)

    exit_code, output = execute_subagent(
        prompt=eff_prompt,
        cwd=args.cwd,
        resume=eff_resume,
        continue_session=args.continue_session,
        worktree=eff_worktree,
        model=args.model,
        provider=args.provider,
        budget=args.budget,
        timeout=args.timeout,
        bare=args.bare,
        strict_mcp=args.strict_mcp,
        with_mcp=args.with_mcp,
        mcp_configs=args.mcp_config,
        chrome=args.chrome,
        allowed_tools=args.allowed_tools or args.tools,
        disallowed_tools=args.disallowed_tools,
        agent=args.agent,
        role=args.role,
        readonly=args.readonly,
        effort=args.effort,
        title=args.title,
        add_dirs=args.add_dir,
        append_system_prompt=args.append_system_prompt,
        permission_mode=args.permission_mode,
        allow_unconfigured=args.allow_unconfigured,
        max_output_chars=args.max_output_chars,
        raw_json=args.raw_json,
        json_output=args.json_output,
        dry_run=args.dry_run,
        quiet=args.quiet,
        fork_session=eff_fork,
        fallback_model=args.fallback_model,
        json_schema=args.json_schema,
        ephemeral=args.ephemeral,
        extra_claude_args=extra_claude_args,
    )

    print(output)
    sys.exit(exit_code)


if __name__ == "__main__":
    main()
