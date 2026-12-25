"""Setup, config, models, doctor, sessions, and native-verb subcommand handlers."""
from __future__ import annotations

import argparse
import json
import os
import shlex
import subprocess
import sys

from . import __version__
from .cli_parser import DELEGATION_MODES, PERMISSION_MODES
from .configuration import (
    NATIVE_CLAUDE_MODEL_ALIASES,
    build_config_payload,
    format_discovery_report,
    format_route_summary,
    format_setup_required_message,
    get_claude_config_dir,
)
from .file_storage import _read_json_dict
from .process_control import _is_valid_pid
from .sessions import (
    VALID_SESSION_STATUSES,
    prune_stale_sessions,
    validate_session_status,
)
from .telemetry import recover_session_telemetry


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


def _normalize_setup_argv(argv: list) -> list:
    """Allow `--claude-args '--no-chrome'` (single leading-dash flag) without requiring `=`."""
    out = []
    i = 0
    while i < len(argv):
        tok = argv[i]
        if tok == "--claude-args" and i + 1 < len(argv):
            out.append(f"--claude-args={argv[i + 1]}")
            i += 2
            continue
        out.append(tok)
        i += 1
    return out


def _safe_claude_args(value) -> list:
    return [x for x in value if isinstance(x, str) and x.strip()] if isinstance(value, (list, tuple)) else []


def list_native_claude_agents(
    cwd: str | None = None,
    *,
    include_all: bool = False,
    claude_path: str | None = None,
    timeout: int = 5,
) -> dict:
    """Query native `claude agents --json` safely, degrading cleanly on older CLIs or timeouts."""
    from . import cli

    resolved = claude_path if claude_path is not None else cli.find_claude()
    if not resolved or not cli._is_executable_file(resolved):
        return {"available": False, "agents": [], "error": "claude binary not found"}
    cmd = [resolved, "agents", "--json"]
    if include_all:
        cmd.append("--all")
    if cwd:
        cmd.extend(["--cwd", cwd])
    try:
        proc = subprocess.run(cmd, check=False, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as exc:
        return {"available": False, "agents": [], "error": str(exc)}
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip().splitlines()
        return {"available": False, "agents": [], "error": err[0][:160] if err else f"exit {proc.returncode}"}
    try:
        data = json.loads(proc.stdout or "[]")
    except ValueError as exc:
        return {"available": False, "agents": [], "error": f"invalid JSON: {exc}"}
    if not isinstance(data, list):
        return {"available": False, "agents": [], "error": f"unexpected payload type: {type(data).__name__}"}
    return {"available": True, "agents": [item for item in data if isinstance(item, dict)], "error": None}


def _count_session_start_hooks(settings: dict) -> int:
    hooks = settings.get("hooks")
    if not isinstance(hooks, dict):
        return 0
    raw = hooks.get("SessionStart")
    if isinstance(raw, list):
        return len(raw)
    if isinstance(raw, dict):
        return len(raw)
    return 1 if raw else 0


def inspect_claude_startup(cwd: str | None = None) -> dict:
    """Read-only summary of Claude Code startup hooks & enabled plugins that load on `-p` runs."""
    candidates = [os.path.join(get_claude_config_dir(), "settings.json")]
    if cwd and os.path.isdir(cwd):
        candidates.append(os.path.join(cwd, ".claude", "settings.json"))
        candidates.append(os.path.join(cwd, ".claude", "settings.local.json"))

    seen_real: set[str] = set()
    files: list[str] = []
    session_start_hooks = 0
    enabled_plugins: set[str] = set()
    for path in candidates:
        real = os.path.realpath(path)
        if real in seen_real:
            continue
        seen_real.add(real)
        data = _read_json_dict(path)
        if not data:
            continue
        files.append(path)
        session_start_hooks += _count_session_start_hooks(data)
        plugins = data.get("enabledPlugins")
        if isinstance(plugins, dict):
            for name, enabled in plugins.items():
                if enabled:
                    enabled_plugins.add(str(name))
        elif isinstance(plugins, list):
            for name in plugins:
                if isinstance(name, str) and name.strip():
                    enabled_plugins.add(name.strip())

    hint = None
    if session_start_hooks > 0 or enabled_plugins:
        hint = (
            "Native Claude Code loads SessionStart hooks and enabled plugins on every `-p` run; "
            "use `--bare` or `setup --claude-args` if you want lighter startup context for high-frequency jobs."
        )
    return {
        "sessionStartHooks": session_start_hooks,
        "enabledPlugins": len(enabled_plugins),
        "files": files,
        "hint": hint,
    }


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
    parser.add_argument(
        "--claude-args",
        default=None,
        help="Optional persistent default flags appended to `claude` (shell-quoted string, e.g. '--no-chrome --strict-mcp-config'; pass '' to clear)",
    )
    parser.add_argument("--replace", action="store_true", help="Replace existing configuration instead of merging partial flags")

    args = parser.parse_args(_normalize_setup_argv(argv))
    env_info = cli.discover_environment()
    if args.discover:
        print(cli._dump_json(env_info) if args.as_json else format_discovery_report(env_info))
        return 0

    write_vals = (
        args.backend, args.provider, args.model, args.delegation_mode, args.permission_mode,
        args.usage_policy, args.scenario, args.note, args.claude_args,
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
        if args.claude_args is None:
            claude_args = [] if args.replace else _safe_claude_args(existing_pol.get("claudeArgs"))
        elif args.claude_args == "":
            claude_args = []
        else:
            claude_args = shlex.split(args.claude_args)
    except ValueError as e:
        return cli._print_cli_error(f"Error: {e}", as_json=args.as_json)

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
        claude_args=claude_args,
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
    args = parser.parse_args(_normalize_setup_argv(argv))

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
    args = parser.parse_args(_normalize_setup_argv(argv))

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
        lines.extend(
            f"  - `{p['provider']}` ({p['status']}, auth={p['auth']}) → `{p['defaultModel']}`"
            for p in cr["providers"]
        )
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
    args = parser.parse_args(_normalize_setup_argv(argv))

    target_cwd = cli.normalize_workspace(args.cwd)
    env_info = cli.discover_environment()
    cfg = env_info.get("config")
    ws_sessions = cli.get_sessions_data(target_cwd) if os.path.isdir(target_cwd) else []
    stale_running = sum(1 for s in ws_sessions if s.get("stale_pid"))
    live_running = sum(1 for s in ws_sessions if s.get("status") == "running" and not s.get("stale_pid") and _is_valid_pid(s.get("pid")))
    interrupted = sum(1 for s in ws_sessions if (s.get("effective_status") or s.get("status")) == "interrupted")
    summary = {
        "registryPath": cli.get_registry_path(target_cwd),
        "total": len(ws_sessions),
        "running": live_running,
        "staleRunning": stale_running,
        "interrupted": interrupted,
    }

    policies = (cfg or {}).get("policies") or {}
    default_route = (cfg or {}).get("defaultRoute") or {}
    startup = inspect_claude_startup(target_cwd)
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
                "usagePolicy": policies.get("usagePolicy") if cfg else None,
                "scenarioOverrides": policies.get("scenarioOverrides", {}) if cfg else {},
                "claudeArgs": _safe_claude_args(policies.get("claudeArgs")) if cfg else [],
            },
            "claude": env_info["claude"],
            "claudeStartup": startup,
            "crouter": env_info["crouter"],
            "agents": env_info["agents"],
            "sessionsSummary": summary,
            "nextStep": None if env_info["configured"] else "Run `claude-subagent setup --discover` and persist a default route.",
        }))
        return 0

    lines = [f"### claude-subagent Doctor (`v{__version__}`)", format_discovery_report(env_info)]
    if cfg:
        lines.append(
            f"- **Default Route**: {format_route_summary(default_route)} | "
            f"`permissionMode={policies.get('permissionMode', 'bypassPermissions')}`, "
            f"`delegationMode={policies.get('delegationMode', 'proactive')}`"
        )
        if policies.get("usagePolicy"):
            lines.append(f"- **Usage Policy**: {policies['usagePolicy']}")
        saved_claude_args = _safe_claude_args(policies.get("claudeArgs"))
        if saved_claude_args:
            lines.append(f"- **Claude Args**: `{' '.join(saved_claude_args)}`")
    else:
        lines.append("- **Next Step**: Run `claude-subagent setup --discover` and persist a default route.")
    lines.append(
        f"- **Workspace Sessions** (`{target_cwd}`): {summary['total']} total "
        f"(running: {summary['running']}, stale: {summary['staleRunning']}, interrupted: {summary['interrupted']})"
    )
    if startup["sessionStartHooks"] or startup["enabledPlugins"]:
        lines.append(
            f"- **Claude Startup**: {startup['sessionStartHooks']} SessionStart hook(s), "
            f"{startup['enabledPlugins']} enabled plugin(s) — {startup['hint']}"
        )
    print("\n".join(lines))
    return 0


def _cmd_show(target_cwd: str, target: str | None, as_json: bool) -> int:
    from . import cli

    if not target:
        return cli._print_cli_error("Error: `show` requires a session ID (e.g. `1`, `#1`, or `latest`).", as_json=as_json)
    entry = cli.resolve_session_entry(target_cwd, target)
    if not entry:
        return cli._print_cli_error(f"Session '{target}' not found in workspace: {target_cwd}", as_json=as_json)

    enriched = cli._enrich_session_entry(entry, workspace_cwd=target_cwd)
    wt = enriched.get("worktree_path")
    rec = recover_session_telemetry(target_cwd, enriched.get("session_id"), worktree_path=wt)
    if enriched.get("id") is None and not rec.get("exists"):
        return cli._print_cli_error(f"Session '{target}' not found in workspace: {target_cwd}", as_json=as_json)
    if rec:
        enriched["transcript"] = rec
    if as_json:
        print(cli._dump_json({"ok": True, "cwd": target_cwd, "session": enriched}))
        return 0

    eff_status = enriched.get("effective_status", enriched.get("status", "completed"))
    lines = [
        f"### Session #{enriched.get('id')} — {enriched.get('title')}",
        f"- **Workspace**: `{target_cwd}`",
        f"- **UUID**: `{enriched.get('session_id')}`",
        f"- **Status**: `{eff_status}`",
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


def _cmd_stop(target_cwd: str, target: str | None, as_json: bool) -> int:
    from . import cli

    if not target:
        return cli._print_cli_error("Error: `stop` requires a session ID (e.g. `1` or `latest`).", as_json=as_json)
    res = cli.stop_session(target_cwd, target)
    if as_json:
        print(cli._dump_json(res))
        return 0 if res.get("ok") else 1
    if res.get("ok"):
        verb = "Stopped running" if res.get("wasRunning") else "Session already idle"
        print(f"{verb}: #{res['id']} (status: {res['status']})")
        return 0
    return cli._print_cli_error(res.get("error"), as_json=False)


def _cmd_delete(target_cwd: str, target: str | None, as_json: bool) -> int:
    from . import cli

    if not target:
        return cli._print_cli_error("Error: `delete` requires a session ID.", as_json=as_json)
    entry = cli.resolve_session_entry(target_cwd, target)
    if not entry or entry.get("id") is None:
        entry = None
    if entry:
        ok_stop, _, _, msg = cli._teardown_running_entry(
            entry, invalid_pid_suffix="record preserved", failed_term_suffix="record preserved",
            is_pid_alive_fn=cli._is_pid_alive, pgid_alive_fn=cli._pgid_alive, terminate_fn=cli._terminate_pid_group,
        )
        if not ok_stop:
            return cli._print_cli_error(msg, as_json=as_json, extra={"cwd": target_cwd, "target": target, "terminated": False})
    ok = bool(entry and cli.delete_session(target_cwd, str(entry["id"]), expected_entry=entry))
    if as_json:
        print(cli._dump_json({"ok": ok, "cwd": target_cwd, "target": target}))
        return 0 if ok else 1
    if ok:
        print(f"Deleted session '{target}' for: {target_cwd}")
        return 0
    return cli._print_cli_error(f"Session '{target}' not found or changed while deleting; current record preserved")


def _cmd_clear(target_cwd: str, as_json: bool) -> int:
    from . import cli

    try:
        removed = cli.clear_sessions(target_cwd)
    except cli.SessionBusyError as error:
        return cli._print_cli_error(str(error), as_json=as_json, extra={"cwd": target_cwd, "removed": 0})
    if as_json:
        print(cli._dump_json({"ok": True, "cwd": target_cwd, "removed": removed}))
    else:
        print(f"Cleared {removed} session(s) for: {target_cwd}")
    return 0


def handle_sessions(argv: list) -> int:
    from . import cli

    parser = argparse.ArgumentParser(
        prog="claude-subagent sessions",
        description="List, inspect, prune, stop, delete, or clear workspace-bound subagent sessions.",
    )
    parser.add_argument("action", nargs="?", default="list", choices=["list", "show", "stop", "delete", "clear", "prune"], help="Session action (default: list)")
    parser.add_argument("target", nargs="?", default=None, help="Session #id or UUID for show/stop/delete")
    parser.add_argument("-C", "--cwd", "--workspace", dest="cwd", default=os.getcwd(), help="Target workspace directory")
    parser.add_argument("--all", dest="show_all", action="store_true", help="Operate across all tracked workspaces")
    parser.add_argument("--status", default=None, help=f"Filter sessions by status ({', '.join(VALID_SESSION_STATUSES)})")
    parser.add_argument("--limit", type=int, default=None, help="Limit number of sessions displayed (>= 0)")
    parser.add_argument("--sort", default=None, choices=["id", "recent"], help="Sort sessions (id, recent)")
    parser.add_argument("--prune", action="store_true", help="Reconcile stale dead-PID running sessions before listing")
    parser.add_argument("--native", action="store_true", help="Also query native `claude agents --json` sessions")
    parser.add_argument("--json", dest="as_json", action="store_true", help="Output machine-readable JSON")
    args = parser.parse_args(_normalize_setup_argv(argv))

    if args.status is not None:
        try:
            args.status = validate_session_status(args.status)
        except ValueError as e:
            return cli._print_cli_error(f"Error: {e}", as_json=args.as_json)
    if args.limit is not None and args.limit < 0:
        return cli._print_cli_error("Error: `--limit` must be >= 0.", as_json=args.as_json)

    target_cwd = cli.normalize_workspace(args.cwd)
    if args.action == "prune":
        res = prune_stale_sessions(cwd=target_cwd, all_workspaces=args.show_all)
        if args.as_json:
            print(cli._dump_json(res))
        else:
            print(
                f"Pruned {res['pruned']} stale session(s) across {res['registriesUpdated']} registry(ies) "
                f"(checked={res['checked']}, live={res['live']}, untracked={res['untracked']})."
            )
        return 0

    if args.action == "list":
        if args.prune:
            prune_stale_sessions(cwd=target_cwd, all_workspaces=args.show_all)
        native_info = (
            list_native_claude_agents(cwd=None if args.show_all else target_cwd, include_all=args.show_all)
            if args.native
            else None
        )
        if args.as_json:
            sessions = (
                cli.list_all_sessions(status=args.status, limit=args.limit, sort_by=args.sort or "recent")
                if args.show_all
                else cli.get_sessions_data(target_cwd, status=args.status, limit=args.limit, sort_by=args.sort)
            )
            payload = {
                "cwd": None if args.show_all else target_cwd,
                "all": args.show_all,
                "registryPath": None if args.show_all else cli.get_registry_path(target_cwd),
                "sessions": sessions,
            }
            if native_info is not None:
                payload["nativeAgents"] = native_info
            print(cli._dump_json(payload))
        else:
            print(cli.get_sessions_text(target_cwd, show_all=args.show_all, status=args.status, limit=args.limit, sort_by=args.sort))
            if native_info is not None:
                print("\nNative Claude Code agents:")
                if not native_info["available"]:
                    print(f"  Unavailable ({native_info['error']})")
                elif not native_info["agents"]:
                    print("  None found.")
                else:
                    for item in native_info["agents"]:
                        ident = item.get("id") or (f"pid:{item.get('pid')}" if item.get("pid") else "-")
                        kind = item.get("kind") or "session"
                        state = item.get("state") or item.get("status") or ("active" if kind == "interactive" else "unknown")
                        name = item.get("name") or item.get("sessionId") or ""
                        item_cwd = item.get("cwd") or ""
                        print(f"  - [{ident}] ({kind}, {state}) {name}" + (f" | {item_cwd}" if item_cwd else ""))
        return 0

    dispatch = {
        "show": lambda: _cmd_show(target_cwd, args.target, args.as_json),
        "stop": lambda: _cmd_stop(target_cwd, args.target, args.as_json),
        "delete": lambda: _cmd_delete(target_cwd, args.target, args.as_json),
        "clear": lambda: _cmd_clear(target_cwd, args.as_json),
    }
    return dispatch[args.action]()


_TARGET_HANDLERS = {
    "show": ("Inspect session status, model, worktree, and transcript path.", _cmd_show),
    "stop": ("Stop a running subagent session by terminating its process group.", _cmd_stop),
    "delete": ("Stop (if running) and remove a session record from the workspace registry.", _cmd_delete),
}


def _handle_target_verb(action: str, argv: list, *, verb_name: str | None = None) -> int:
    from . import cli

    prog_verb = verb_name or ("rm" if action == "delete" else action)
    desc, fn = _TARGET_HANDLERS[action]
    parser = argparse.ArgumentParser(prog=f"claude-subagent {prog_verb}", description=desc)
    parser.add_argument("target", nargs="?", default=None, help="Session #id, 'latest', or UUID")
    parser.add_argument("-C", "--cwd", "--workspace", dest="cwd", default=os.getcwd(), help="Target workspace directory")
    parser.add_argument("--json", dest="as_json", action="store_true", help="Output machine-readable JSON")
    ns = parser.parse_args(argv)
    return fn(cli.normalize_workspace(ns.cwd), ns.target, ns.as_json)
