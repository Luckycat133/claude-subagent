"""
Headless Claude Code Subagent Runner (`claude-subagent`).

Native-grade subagent CLI for Codex, Antigravity, Cursor, Gemini CLI, and terminal
workflows. Zero external dependencies (Python 3.9+ stdlib only).
"""

from __future__ import annotations

import contextlib
import functools
import json
import os
import sys

from . import __version__, teams  # noqa: F401
from .cli_parser import (
    DELEGATION_MODES,
    FOLLOWUP_VERBS,
    PERMISSION_MODES,
    TOOL_PRESETS,
    build_parser,
)
from .completion import handle_completion
from .configuration import (
    NATIVE_CLAUDE_MODEL_ALIASES,  # noqa: F401
    _is_executable_file,
    _parse_crouter_list,  # noqa: F401
    build_config_payload,  # noqa: F401
    discover_environment,  # noqa: F401
    find_claude,
    find_crouter,
    format_discovery_report,  # noqa: F401
    format_route_summary,  # noqa: F401
    format_setup_required_message,  # noqa: F401
    get_claude_config_dir,
    get_config_path,
    load_config,
    reset_config,
    resolve_crouter_model,  # noqa: F401
    resolve_effective_route,  # noqa: F401
    save_config,
)
from .file_storage import normalize_workspace
from .git_inspection import (
    capture_git_baseline,  # noqa: F401
    detect_worktree_info,  # noqa: F401
    get_git_changes,  # noqa: F401
    get_git_head,  # noqa: F401
    list_git_worktrees,  # noqa: F401
    resolve_git_outcome,  # noqa: F401
    snapshot_git_state,  # noqa: F401
)
from .process_control import (
    _is_pid_alive,
    _pgid_alive,
    _terminate_pid_group,
    run_subprocess_streaming,  # noqa: F401
)
from .runner import (
    _resolve_session_target,  # noqa: F401
    execute_subagent,
)
from .sessions import (
    SessionBusyError,  # noqa: F401
    _enrich_session_entry,
    _teardown_running_entry,
    clear_sessions,
    delete_session,
    finalize_session,  # noqa: F401
    get_registry_path,
    get_sessions_data,
    get_sessions_text,  # noqa: F401
    list_all_sessions,
    load_registry,  # noqa: F401
    make_title,  # noqa: F401
    prune_stale_sessions,
    record_session,  # noqa: F401
    register_running_session,  # noqa: F401
    resolve_session,  # noqa: F401
    resolve_session_entry,
    save_registry,  # noqa: F401
    stop_session,
    update_session_pid,  # noqa: F401
)
from .subcommands import (
    _handle_target_verb,
    _parse_scenario_args,  # noqa: F401
    handle_config,
    handle_doctor,
    handle_models,
    handle_sessions,
    handle_setup,
)
from .teams import handle_team
from .telemetry import (
    StreamStateTracker,  # noqa: F401
    _encode_claude_project_dir,  # noqa: F401
    clean_output,  # noqa: F401
    extract_actual_model,  # noqa: F401
    format_delivery_report,  # noqa: F401
    format_metrics,  # noqa: F401
    is_free_or_local_model,  # noqa: F401
    parse_stream_event,  # noqa: F401
    recover_session_telemetry,  # noqa: F401
    render_run_output,  # noqa: F401
    truncate_error,  # noqa: F401
)

EXIT_SETUP_REQUIRED = 2

__all__ = [
    "DELEGATION_MODES",
    "EXIT_SETUP_REQUIRED",
    "FOLLOWUP_VERBS",
    "PERMISSION_MODES",
    "TOOL_PRESETS",
    "_enrich_session_entry",
    "_handle_target_verb",
    "_is_pid_alive",
    "_pgid_alive",
    "_teardown_running_entry",
    "_terminate_pid_group",
    "build_command",
    "build_parser",
    "clear_sessions",
    "delete_session",
    "execute_subagent",
    "get_config_path",
    "get_registry_path",
    "get_sessions_data",
    "handle_completion",
    "handle_config",
    "handle_doctor",
    "handle_models",
    "handle_sessions",
    "handle_setup",
    "handle_team",
    "list_all_sessions",
    "load_config",
    "main",
    "normalize_workspace",
    "prune_stale_sessions",
    "reset_config",
    "resolve_agents_input",
    "resolve_json_schema_input",
    "resolve_prompt_input",
    "resolve_session_entry",
    "save_config",
    "stop_session",
]


def _dump_json(payload) -> str:
    return json.dumps(payload, indent=2, ensure_ascii=False)


def _print_cli_error(message: str, *, as_json: bool = False, extra: dict | None = None) -> int:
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
        with contextlib.suppress(OSError, ValueError):
            sys.stderr.write(msg.rstrip() + "\n")
            sys.stderr.flush()


def _read_input_file(value: str):
    if value and "\n" not in value and len(value) < 512:
        with contextlib.suppress(OSError, UnicodeDecodeError):
            if os.path.isfile(value):
                with open(value, encoding="utf-8") as stream:
                    return stream.read()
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


def resolve_agents_input(value: str) -> str:
    """Resolve inline JSON object string or a path to a JSON file for --agents."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Invalid --agents value: expected a non-empty JSON object string or file path.")
    content = _read_input_file(value)
    raw = value if content is None else content.strip()
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid --agents JSON: {exc.msg}") from exc
    if not isinstance(parsed, dict):
        raise TypeError(f"Invalid --agents value: expected a JSON object, got {type(parsed).__name__}.")
    return raw


def _resolve_role_defaults(
    role: str | None = None,
    agent: str | None = None,
    allowed_tools: str | None = None,
    readonly: bool = False,
) -> tuple:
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
            if not eff_agent and os.path.isfile(os.path.join(get_claude_config_dir(), "agents", f"{agent_name}.md")):
                eff_agent = agent_name
            elif not eff_tools and fallback_tools:
                eff_tools = fallback_tools
    return eff_agent, eff_tools


def _has_claude_flag(args: list | None, *flags: str) -> bool:
    return any(tok in flags or any(tok.startswith(f"{flag}=") for flag in flags) for tok in (args or ()))


def _append_opt(args_list: list, flag: str, value, *, strip: bool = True):
    if value is not None:
        text = str(value).strip() if strip else str(value)
        if text:
            args_list.extend([flag, text])


def build_command(
    prompt: str,
    backend: str | None = None,
    provider: str | None = None,
    model: str | None = None,
    resume_uuid: str | None = None,
    continue_session: bool = False,
    session_id: str | None = None,
    worktree=None,
    budget=None,
    bare: bool = False,
    strict_mcp: bool = False,
    allowed_tools: str | None = None,
    disallowed_tools: str | None = None,
    agent: str | None = None,
    agents: str | None = None,
    forward_subagent_text: bool = False,
    effort: str | None = None,
    title: str | None = None,
    add_dirs: list | None = None,
    append_system_prompt: str | None = None,
    permission_mode: str = "bypassPermissions",
    crouter_path: str | None = None,
    claude_path: str | None = None,
    output_format: str = "stream-json",
    chrome: bool | None = None,
    mcp_configs: list | None = None,
    fork_session: bool = False,
    fallback_model: str | None = None,
    json_schema: str | None = None,
    no_session_persistence: bool = False,
    extra_claude_args: list | None = None,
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
    if not _has_claude_flag(extra_claude_args, "--chrome", "--no-chrome"):
        if chrome is True:
            claude_args.append("--chrome")
        elif chrome is False:
            claude_args.append("--no-chrome")

    if bare:
        claude_args.append("--bare")
    if strict_mcp and not _has_claude_flag(extra_claude_args, "--strict-mcp-config"):
        claude_args.append("--strict-mcp-config")
    for cfg in mcp_configs or []:
        _append_opt(claude_args, "--mcp-config", cfg)

    if allowed_tools and allowed_tools.strip():
        claude_args.extend(["--tools", TOOL_PRESETS.get(allowed_tools.strip().lower(), allowed_tools.strip())])

    eff_effort = None if _has_claude_flag(extra_claude_args, "--effort") else effort
    for flag, val in (
        ("--disallowedTools", disallowed_tools),
        ("--agent", agent),
        ("--agents", agents),
        ("--effort", eff_effort),
        ("-n", title),
    ):
        _append_opt(claude_args, flag, val)
    if (
        eff_format == "stream-json"
        and (forward_subagent_text or bool(agents))
        and not _has_claude_flag(extra_claude_args, "--forward-subagent-text")
    ):
        claude_args.append("--forward-subagent-text")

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

    norm_model = (model or "").strip() or None
    has_agent = bool(agent and agent.strip()) or _has_claude_flag(extra_claude_args, "--agent")
    has_extra_model = _has_claude_flag(extra_claude_args, "--model")

    want_native = norm_backend == "native" or norm_provider == "claude"
    if norm_backend == "crouter" and not crouter_usable:
        raise ValueError(
            "Configured backend is 'crouter', but `crouter` was not found in PATH (or CLAUDE_SUBAGENT_CROUTER). "
            "Install crouter or re-run `claude-subagent setup --backend native --provider claude`."
        )

    if crouter_usable and not want_native:
        if norm_provider in ("", "default", "auto", "native"):
            cmd = [resolved_crouter, "run"] + (["--once", "--model", norm_model] if norm_model else [])
        else:
            cmd = [resolved_crouter, norm_provider, "--once"] + (["--model", norm_model] if norm_model else [])
        if norm_model and has_agent and not has_extra_model:
            claude_args.extend(["--model", norm_model])
        if extra_claude_args:
            claude_args.extend(extra_claude_args)
        return cmd + ["--"] + claude_args

    if norm_provider not in ("", "default", "auto", "native", "claude"):
        raise ValueError(
            f"--provider '{norm_provider}' requires `crouter` in PATH (or CLAUDE_SUBAGENT_CROUTER). "
            "Omit --provider or pass --provider claude to run native Claude Code directly."
        )
    resolved_claude = find_claude() if claude_path is None else claude_path
    if norm_model and not has_extra_model:
        claude_args.extend(["--model", norm_model])
    if extra_claude_args:
        claude_args.extend(extra_claude_args)
    return [resolved_claude] + claude_args


_DISPATCH_VERBS = frozenset({
    "setup", "config", "models", "doctor", "sessions", "team", "tui", "webui", "dashboard", "completion",
    "list", "ps", "clear", "show", "stop", "rm", "close",
    "run", *FOLLOWUP_VERBS,
})


@functools.lru_cache(maxsize=1)
def _parser_flag_kinds() -> tuple[frozenset[str], frozenset[str], frozenset[str]]:
    bool_flags, value_flags, optional_flags = set(), set(), set()
    for action in build_parser()._actions:
        if not action.option_strings:
            continue
        target = bool_flags if action.nargs == 0 else (optional_flags if action.nargs == "?" else value_flags)
        target.update(action.option_strings)
    return frozenset(bool_flags), frozenset(value_flags), frozenset(optional_flags)


def _scan_first_positional(tokens: list, *, stop_on_verbs: frozenset = frozenset()) -> tuple[int | None, list[int]]:
    """Walk past registered CLI flags and return `(first_positional_idx, bare_optional_indices)`."""
    bool_flags, value_flags, optional_flags = _parser_flag_kinds()
    i, n, bare_opt = 0, len(tokens), []
    while i < n:
        tok = tokens[i]
        if tok == "--" or tok in ("-h", "--help", "-V", "--version"):
            return None, bare_opt
        if tok.startswith("--") and "=" in tok:
            if tok.split("=", 1)[0] in (value_flags | optional_flags):
                i += 1
                continue
            return None, bare_opt
        if tok in bool_flags:
            i += 1
        elif tok in value_flags:
            if i + 1 >= n:
                return None, bare_opt
            i += 2
        elif tok in optional_flags:
            if i + 1 < n and not tokens[i + 1].startswith("-") and tokens[i + 1] not in stop_on_verbs:
                i += 2
            else:
                bare_opt.append(i)
                i += 1
        elif tok.startswith("-"):
            return None, bare_opt
        else:
            return i, bare_opt
    return None, bare_opt


def _extract_leading_verb(raw_argv: list) -> tuple[str | None, list]:
    """Find a subcommand verb even when registered CLI flags precede it."""
    pos_idx, bare_opt = _scan_first_positional(raw_argv, stop_on_verbs=_DISPATCH_VERBS)
    if pos_idx is None or raw_argv[pos_idx] not in _DISPATCH_VERBS:
        return None, list(raw_argv)
    tok = raw_argv[pos_idx]
    leading, trailing = list(raw_argv[:pos_idx]), list(raw_argv[pos_idx + 1:])
    if bare_opt:
        bare_set = set(bare_opt)
        leading = [t for idx_l, t in enumerate(leading) if idx_l not in bare_set]
        bare_tokens = [raw_argv[idx_l] for idx_l in bare_opt]
        if "--" in trailing:
            sep = trailing.index("--")
            return tok, leading + trailing[:sep] + bare_tokens + trailing[sep:]
        return tok, leading + trailing + bare_tokens
    return tok, leading + trailing


def main(argv=None):
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    verb, verb_rest = _extract_leading_verb(raw_argv)

    direct_handlers = {
        "setup": handle_setup,
        "config": handle_config,
        "models": handle_models,
        "doctor": handle_doctor,
        "sessions": handle_sessions,
        "team": handle_team,
        "tui": lambda argv: handle_team(["watch", *argv]),
        "webui": lambda argv: teams._cmd_webui(argv),
        "dashboard": lambda argv: teams._cmd_webui(argv),
        "completion": handle_completion,
    }
    if verb in direct_handlers:
        sys.exit(direct_handlers[verb](verb_rest))
    if verb in ("list", "ps"):
        sys.exit(handle_sessions(["list"] + verb_rest))
    if verb == "clear":
        sys.exit(handle_sessions(["clear"] + verb_rest))

    target_verbs = {"show": "show", "stop": "stop", "rm": "delete", "close": "delete"}
    if verb in target_verbs:
        sys.exit(_handle_target_verb(target_verbs[verb], verb_rest, verb_name=verb))

    sub_verb = None
    preset_resume = None
    if verb == "run" or verb in FOLLOWUP_VERBS:
        sub_verb = verb
        raw_argv = verb_rest
        if sub_verb in FOLLOWUP_VERBS:
            pos_idx, _ = _scan_first_positional(raw_argv)
            if pos_idx is not None:
                pre_sep = raw_argv[:raw_argv.index("--")] if "--" in raw_argv else raw_argv
                has_explicit = any(
                    t in ("-r", "--resume", "-c", "--continue-session") or t.startswith("--resume=")
                    for t in pre_sep
                )
                if not has_explicit:
                    preset_resume = raw_argv[pos_idx]
                    raw_argv = raw_argv[:pos_idx] + raw_argv[pos_idx + 1:]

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
    if sub_verb in FOLLOWUP_VERBS and not preset_resume and not args.resume and not args.continue_session and pos:
        preset_resume = pos.pop(0)

    eff_resume = args.resume or preset_resume
    eff_fork = args.fork_session or (sub_verb == "fork")
    if sub_verb in FOLLOWUP_VERBS and not eff_resume and not args.continue_session:
        sys.exit(_print_cli_error(f"Error: `{sub_verb}` requires a session ID (e.g. `claude-subagent {sub_verb} 1 \"...\"`).", as_json=args.json_output))

    eff_prompt = args.prompt or (" ".join(pos) if pos else None)
    eff_worktree = args.worktree
    if not eff_prompt and sys.stdin is not None and not sys.stdin.isatty():
        stdin_data = sys.stdin.read()
        if stdin_data and stdin_data.strip():
            eff_prompt = stdin_data

    if not eff_prompt and isinstance(eff_worktree, str) and (" " in eff_worktree or "\n" in eff_worktree or len(eff_worktree) > 40):
        eff_prompt, eff_worktree = eff_worktree, True

    if not eff_prompt:
        if sub_verb in FOLLOWUP_VERBS:
            sys.exit(_print_cli_error(f"Error: Missing message for `{sub_verb}`.", as_json=args.json_output))
        parser.print_help()
        sys.exit(1)

    exit_code, output = execute_subagent(
        prompt=eff_prompt, cwd=args.cwd, resume=eff_resume, continue_session=args.continue_session,
        worktree=eff_worktree, model=args.model, provider=args.provider, budget=args.budget,
        timeout=args.timeout, bare=args.bare, strict_mcp=args.strict_mcp, with_mcp=args.with_mcp,
        mcp_configs=args.mcp_config, chrome=args.chrome, allowed_tools=args.allowed_tools or args.tools,
        disallowed_tools=args.disallowed_tools, agent=args.agent, agents=args.agents,
        forward_subagent_text=args.forward_subagent_text, role=args.role, readonly=args.readonly,
        effort=args.effort, title=args.title, add_dirs=args.add_dir,
        append_system_prompt=args.append_system_prompt, permission_mode=args.permission_mode,
        allow_unconfigured=args.allow_unconfigured, max_output_chars=args.max_output_chars,
        raw_json=args.raw_json, json_output=args.json_output, dry_run=args.dry_run, quiet=args.quiet,
        fork_session=eff_fork, fallback_model=args.fallback_model, json_schema=args.json_schema,
        ephemeral=args.ephemeral, extra_claude_args=extra_claude_args,
    )
    try:
        print(output)
    except BrokenPipeError:
        with contextlib.suppress(OSError):
            sys.stdout.close()
        sys.exit(0)
    sys.exit(exit_code)


if __name__ == "__main__":
    main()
