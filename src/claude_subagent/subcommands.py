"""Setup, config, models, doctor, sessions, and native-verb subcommand handlers."""
from __future__ import annotations

import argparse
import os
import sys

from . import __version__
from .cli_parser import DELEGATION_MODES, PERMISSION_MODES
from .configuration import (
    NATIVE_CLAUDE_MODEL_ALIASES,
    build_config_payload,
    format_crouter_provider_lines,
    format_discovery_report,
    format_route_summary,
    format_setup_required_message,
)
from .telemetry import recover_session_telemetry, recover_transcript_with_worktree


def _parse_scenario_args(items: list, existing: dict | None = None) -> dict:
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
    from . import cli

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
    env_info = cli.discover_environment()
    if args.discover:
        print(cli._dump_json(env_info) if args.as_json else format_discovery_report(env_info))
        return 0

    write_vals = (
        args.backend, args.provider, args.model, args.delegation_mode, args.permission_mode,
        args.usage_policy, args.scenario, args.note, args.strict_mcp_default,
    )
    if all(v is None for v in write_vals):
        if not sys.stdin.isatty():
            print(cli._dump_json(env_info) if args.as_json else format_setup_required_message(env_info))
            return cli.EXIT_SETUP_REQUIRED

        print(format_discovery_report(env_info))
        print("\n--- Interactive First-Run Setup (saved as persistent default) ---")
        default_backend = "crouter" if env_info["crouter"]["installed"] else "native"
        backend = input(f"Backend [crouter/native] ({default_backend}): ").strip() or default_backend
        default_prov = "claude" if backend == "native" else (env_info["crouter"].get("activeSelection") or "openrouter")
        provider = input(f"Default provider ({default_prov}): ").strip() or default_prov
        model = input("Default model ID (leave blank for provider default): ").strip() or None
        delegation_mode = input("Delegation mode [proactive/ask-first/explicit-only] (proactive): ").strip() or "proactive"
        usage_policy = input("Optional usage policy / reminder note (blank for none): ").strip() or ""
        path = cli.save_config(build_config_payload(backend=backend, provider=provider, model=model, delegation_mode=delegation_mode, usage_policy=usage_policy))
        print(f"\nSaved persistent configuration to: {path}")
        return 0

    existing = {} if args.replace else (cli.load_config() or {})
    existing_route = existing.get("defaultRoute") or {}
    existing_pol = existing.get("policies") or {}
    try:
        scenarios = _parse_scenario_args(args.scenario, existing=existing_pol.get("scenarioOverrides") or {})
    except ValueError as e:
        return cli._print_cli_error(f"Error: {e}")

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
    path = cli.save_config(cfg)
    if args.as_json:
        print(cli._dump_json({"configPath": path, "config": cfg}))
    else:
        print(f"Saved persistent configuration to: {path}")
        print(cli._dump_json(cfg))
    return 0


def handle_config(argv: list) -> int:
    from . import cli

    parser = argparse.ArgumentParser(prog="claude-subagent config", description="Inspect or reset persistent claude-subagent configuration.")
    parser.add_argument("action", choices=["show", "path", "reset"], help="Config action")
    args = parser.parse_args(argv)

    if args.action == "path":
        print(cli.get_config_path())
        return 0
    if args.action == "reset":
        print("Reset persistent configuration." if cli.reset_config() else "No configuration file existed.")
        return 0

    cfg = cli.load_config()
    if cfg is None:
        print(f"Not configured yet (expected path: {cli.get_config_path()}). Run `claude-subagent setup --discover`.")
        return cli.EXIT_SETUP_REQUIRED
    print(cli._dump_json(cfg))
    return 0


def handle_models(argv: list) -> int:
    from . import cli

    parser = argparse.ArgumentParser(
        prog="claude-subagent models",
        description="List saved default route, native Claude aliases, and configured crouter provider models.",
    )
    parser.add_argument("--json", dest="as_json", action="store_true", help="Output machine-readable JSON")
    args = parser.parse_args(argv)

    env_info = cli.discover_environment()
    default_route = (env_info.get("config") or {}).get("defaultRoute")
    if args.as_json:
        print(cli._dump_json({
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
    from . import cli

    parser = argparse.ArgumentParser(
        prog="claude-subagent doctor",
        description="Read-only health check for claude-subagent config, binaries, routes, and workspace sessions.",
    )
    parser.add_argument("-C", "--cwd", "--workspace", dest="cwd", default=os.getcwd(), help="Target workspace directory")
    parser.add_argument("--json", dest="as_json", action="store_true", help="Output machine-readable JSON")
    args = parser.parse_args(argv)

    target_cwd = cli.normalize_workspace(args.cwd)
    env_info = cli.discover_environment()
    cfg = env_info.get("config")
    sessions = cli.get_sessions_data(target_cwd) if os.path.isdir(target_cwd) else []
    running_count = sum(1 for s in sessions if s.get("effective_status") == "running")
    interrupted_count = sum(1 for s in sessions if s.get("effective_status") == "interrupted")

    policies = (cfg or {}).get("policies") or {}
    default_route = (cfg or {}).get("defaultRoute") or {}
    if args.as_json:
        print(cli._dump_json({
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
                "registryPath": cli.get_registry_path(target_cwd),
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
    from . import cli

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
    target_cwd = cli.normalize_workspace(args.cwd)

    if args.action == "list":
        sessions = cli.list_all_sessions() if args.show_all else cli.get_sessions_data(target_cwd)
        if args.as_json:
            print(cli._dump_json({
                "cwd": None if args.show_all else target_cwd,
                "all": args.show_all,
                "registryPath": None if args.show_all else cli.get_registry_path(target_cwd),
                "sessions": sessions,
            }))
        else:
            cli.list_sessions(target_cwd, show_all=args.show_all)
        return 0

    if args.action == "show":
        if not args.target:
            return cli._print_cli_error("Error: `sessions show` requires a session ID (e.g. `1`, `#1`, or `latest`).", as_json=args.as_json)
        entry = cli.resolve_session_entry(target_cwd, args.target)
        if not entry:
            return cli._print_cli_error(f"Session '{args.target}' not found in workspace: {target_cwd}", as_json=args.as_json)

        enriched = next(
            (s for s in cli.get_sessions_data(target_cwd) if s.get("id") == entry.get("id")),
            cli._enrich_session_entry(entry, workspace_cwd=target_cwd),
        )
        wt = enriched.get("worktree_path")
        rec = recover_transcript_with_worktree(target_cwd, enriched.get("session_id"), worktree_path=wt, recover_fn=recover_session_telemetry)
        enriched["transcript"] = rec
        if args.as_json:
            print(cli._dump_json({"ok": True, "cwd": target_cwd, "session": enriched}))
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
            return cli._print_cli_error("Error: `stop` requires a session ID (e.g. `1` or `latest`).", as_json=args.as_json)
        res = cli.stop_session(target_cwd, args.target)
        if args.as_json:
            print(cli._dump_json(res))
            return 0 if res.get("ok") else 1
        if res.get("ok"):
            verb = "Stopped running" if res.get("wasRunning") else "Session already idle"
            print(f"{verb}: #{res['id']} (status: {res['status']})")
            return 0
        return cli._print_cli_error(res.get("error"), as_json=False)

    if args.action == "delete":
        if not args.target:
            return cli._print_cli_error("Error: `sessions delete` requires a session ID.", as_json=args.as_json)
        entry = cli.resolve_session_entry(target_cwd, args.target)
        if entry:
            ok_stop, _, _, msg = cli._teardown_running_entry(
                entry, invalid_pid_suffix="record preserved", failed_term_suffix="record preserved",
                is_pid_alive_fn=cli._is_pid_alive, pgid_alive_fn=cli._pgid_alive, terminate_fn=cli._terminate_pid_group,
            )
            if not ok_stop:
                return cli._print_cli_error(msg, as_json=args.as_json, extra={"cwd": target_cwd, "target": args.target, "terminated": False})
        ok = bool(entry and cli.delete_session(target_cwd, args.target, expected_entry=entry))
        if args.as_json:
            print(cli._dump_json({"ok": ok, "cwd": target_cwd, "target": args.target}))
            return 0 if ok else 1
        if ok:
            print(f"Deleted session '{args.target}' for: {target_cwd}")
            return 0
        return cli._print_cli_error(f"Session '{args.target}' not found or changed while deleting; current record preserved")

    removed = cli.clear_sessions(target_cwd)
    if args.as_json:
        print(cli._dump_json({"ok": True, "cwd": target_cwd, "removed": removed}))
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
