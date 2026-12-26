"""Persistent route configuration and read-only executable discovery."""
from __future__ import annotations

import datetime
import json
import os
import shutil
import subprocess

from . import __version__
from .file_storage import (
    _file_lock,
    _read_json_dict,
    _write_json_atomic,
    resolve_xdg_path,
)

EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")
NATIVE_CLAUDE_MODEL_ALIASES = ("sonnet", "opus", "haiku", "fable")


def _is_executable_file(path: str) -> bool:
    return bool(path and os.path.isfile(path) and os.access(path, os.X_OK))


def _locate_executable(name: str, env_var: str, *, strict_override: bool, fallback: str) -> str:
    override = os.environ.get(env_var, "").strip()
    if override:
        expanded = os.path.expanduser(override)
        if strict_override:
            return expanded if _is_executable_file(expanded) else ""
        return expanded
    found = shutil.which(name)
    if found and _is_executable_file(found):
        return found
    local_bin = os.path.expanduser(f"~/.local/bin/{name}")
    if _is_executable_file(local_bin):
        return local_bin
    return fallback


def get_claude_config_dir() -> str:
    """Resolve Claude Code config directory (`CLAUDE_CONFIG_DIR` or `~/.claude`)."""
    return os.path.expanduser(os.environ.get("CLAUDE_CONFIG_DIR", "").strip() or "~/.claude")


def get_config_path() -> str:
    """Resolve persistent user config path (env override or XDG config dir)."""
    return resolve_xdg_path("CLAUDE_SUBAGENT_CONFIG", "XDG_CONFIG_HOME", "~/.config", "claude-subagent", "config.json")


def find_crouter() -> str:
    """Locate optional `crouter` executable unless disabled via CLAUDE_SUBAGENT_NO_CROUTER=1."""
    if os.environ.get("CLAUDE_SUBAGENT_NO_CROUTER", "").strip().lower() in ("1", "true", "yes"):
        return ""
    return _locate_executable("crouter", "CLAUDE_SUBAGENT_CROUTER", strict_override=True, fallback="")


def find_claude() -> str:
    """Locate the `claude` CLI executable."""
    return _locate_executable("claude", "CLAUDE_SUBAGENT_CLAUDE", strict_override=False, fallback="claude")


def load_config() -> dict:
    """Load persistent configuration dict, or return None if not yet configured."""
    data = _read_json_dict(get_config_path())
    return data if (data and data.get("configured")) else None


def save_config(data: dict) -> str:
    """Atomically save persistent configuration to config.json and return its path."""
    cfg_path = get_config_path()
    with _file_lock(cfg_path + ".lock", exclusive=True):
        _write_json_atomic(cfg_path, data)
    return cfg_path


def reset_config() -> bool:
    """Delete persistent config.json if present."""
    cfg_path = get_config_path()
    lock_path = cfg_path + ".lock"
    if not os.path.exists(cfg_path) and not os.path.exists(lock_path):
        os.makedirs(os.path.dirname(os.path.abspath(lock_path)), exist_ok=True)
        with _file_lock(lock_path, exclusive=True):
            return False
    with _file_lock(lock_path, exclusive=True):
        try:
            os.unlink(cfg_path)
            return True
        except FileNotFoundError:
            return False


def _parse_crouter_list(output: str) -> list:
    """Parse tabular output of `crouter list` into structured provider dicts."""
    providers = []
    for line in (output or "").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("PROVIDER ") or stripped[0].isdigit():
            continue
        parts = stripped.split()
        if len(parts) >= 4:
            providers.append(
                {
                    "provider": parts[0],
                    "status": parts[1],
                    "auth": parts[2],
                    "defaultModel": parts[3],
                    "endpoint": parts[4] if len(parts) >= 5 else "",
                }
            )
    return providers


def _probe_command_stdout(cmd: list, timeout: float = 5.0):
    """Execute a read-only probe command and return stdout text on exit 0, else None."""
    try:
        proc = subprocess.run(
            cmd,
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        return proc.stdout if proc.returncode == 0 else None
    except (OSError, subprocess.SubprocessError):
        return None


def resolve_crouter_model(
    provider: str | None,
    model: str | None = None,
    crouter_path: str | None = None,
) -> str | None:
    """Resolve the concrete model ID `crouter` will launch for `provider`/`model` via read-only probes."""
    resolved_crouter = find_crouter() if crouter_path is None else crouter_path
    norm_model = (model or "").strip() or None
    if not _is_executable_file(resolved_crouter):
        return norm_model

    norm_provider = (provider or "").strip()
    if norm_provider == "claude":
        return norm_model
    if norm_provider in ("", "default", "auto", "native"):
        use_out = _probe_command_stdout([resolved_crouter, "use"])
        active = use_out.strip().splitlines()[0].strip() if (use_out and use_out.strip()) else ""
        if not active or active == "claude" or active.startswith("app/") or any(ch.isspace() for ch in active):
            return norm_model
        norm_provider = active

    plan_cmd = [resolved_crouter, norm_provider, "--once"] + (["--model", norm_model] if norm_model else []) + ["--plan"]
    plan_out = _probe_command_stdout(plan_cmd)
    if plan_out:
        try:
            planned = json.loads(plan_out)
            if isinstance(planned, dict) and isinstance(planned.get("model"), str) and planned["model"].strip():
                return planned["model"].strip()
        except ValueError:
            pass

    if norm_model:
        return norm_model

    list_out = _probe_command_stdout([resolved_crouter, "list"])
    if list_out:
        for entry in _parse_crouter_list(list_out):
            if entry["provider"] == norm_provider and entry.get("defaultModel"):
                return entry["defaultModel"]
    return None


def discover_environment(crouter_path: str | None = None, claude_path: str | None = None) -> dict:
    """Read-only inspection of available Claude CLI, crouter providers/models, agents, and config."""
    resolved_claude = find_claude() if claude_path is None else claude_path
    resolved_crouter = find_crouter() if crouter_path is None else crouter_path

    ver_out = _probe_command_stdout([resolved_claude, "--version"])
    claude_available = ver_out is not None
    claude_version = (ver_out.strip().splitlines()[0] if ver_out.strip() else "unknown") if claude_available else None

    crouter_info = {"installed": False, "path": None, "activeSelection": None, "providers": []}
    if _is_executable_file(resolved_crouter):
        crouter_info["installed"] = True
        crouter_info["path"] = resolved_crouter
        use_out = _probe_command_stdout([resolved_crouter, "use"])
        if use_out and use_out.strip():
            crouter_info["activeSelection"] = use_out.strip().splitlines()[0]
        list_out = _probe_command_stdout([resolved_crouter, "list"])
        if list_out is not None:
            crouter_info["providers"] = _parse_crouter_list(list_out)

    agents = []
    agents_dir = os.path.join(get_claude_config_dir(), "agents")
    if os.path.isdir(agents_dir):
        agents = [fname[:-3] for fname in sorted(os.listdir(agents_dir)) if fname.endswith(".md")]

    cfg = load_config()
    return {
        "version": __version__,
        "configPath": get_config_path(),
        "configured": cfg is not None,
        "config": cfg,
        "claude": {
            "available": claude_available,
            "path": resolved_claude,
            "version": claude_version,
        },
        "crouter": crouter_info,
        "agents": agents,
    }


def format_route_summary(route: dict) -> str:
    """Format a defaultRoute dict consistently across discovery, models, and doctor reports."""
    return (
        f"`{route.get('backend')}` / "
        f"`{route.get('provider') or 'auto'}` / "
        f"`{route.get('model') or 'provider-default'}`"
    )


def format_discovery_report(env_info: dict) -> str:
    """Format human/agent-readable discovery summary."""
    cl = env_info["claude"]
    ver_suffix = f", {cl['version']}" if cl.get("version") else ""
    lines = [
        "### claude-subagent Environment Discovery",
        f"- **Config Path**: `{env_info['configPath']}` (configured: `{env_info['configured']}`)",
        f"- **Claude Code CLI**: {'available' if cl['available'] else 'NOT FOUND'} (`{cl['path']}`{ver_suffix})",
    ]
    cr = env_info["crouter"]
    if cr["installed"]:
        lines.append(
            f"- **crouter**: installed (`{cr['path']}` | current `crouter use`: `{cr.get('activeSelection') or 'unset'}`)"
        )
        if cr["providers"]:
            lines.append("- **Configured crouter Providers & Default Models**:")
            lines.extend(
                f"  - `{p['provider']}` ({p['status']}, auth={p['auth']}) → `{p['defaultModel']}`"
                for p in cr["providers"]
            )
    else:
        lines.append("- **crouter**: not installed (optional — native `claude` works directly)")

    if env_info["agents"]:
        lines.append(f"- **Local Claude Agents (`~/.claude/agents/`)**: {', '.join(f'`{a}`' for a in env_info['agents'])}")
    else:
        lines.append("- **Local Claude Agents**: none installed")

    return "\n".join(lines)


def format_setup_required_message(env_info: dict) -> str:
    """Clear actionable message emitted when first-run setup has not been completed."""
    return "\n".join([
        "### [claude-subagent: SETUP_REQUIRED]",
        "No persistent subagent config found yet. Confirm the default route & policy with the user and persist once:",
        "",
        format_discovery_report(env_info),
        "",
        "```bash",
        "claude-subagent setup --backend native --provider claude --delegation-mode proactive",
        "# or with crouter:",
        "claude-subagent setup --backend crouter --provider openrouter --model <model-id> --delegation-mode proactive",
        "```",
        "*(Or pass explicit `--provider`/`-m`, or `--allow-unconfigured` for a one-off run.)*",
    ])


def _normalize_claude_args(claude_args) -> list:
    if claude_args is None:
        return []
    if not isinstance(claude_args, (list, tuple)):
        raise TypeError("claude_args must be a list or tuple of strings.")
    normalized = []
    for item in claude_args:
        if not isinstance(item, str):
            raise TypeError("claude_args entries must be strings.")
        text = item.strip()
        if text:
            normalized.append(text)
    return normalized


def build_config_payload(
    backend: str,
    provider: str | None = None,
    model: str | None = None,
    delegation_mode: str = "proactive",
    usage_policy: str | None = None,
    scenario_overrides: dict | None = None,
    permission_mode: str = "bypassPermissions",
    note: str | None = None,
    claude_args: list | None = None,
) -> dict:
    """Create normalized schemaVersion=1 config dict."""
    norm_backend = (backend or "native").strip().lower()
    if norm_backend not in ("crouter", "native"):
        raise ValueError(f"Unsupported backend: {backend}")

    norm_provider = (provider or ("claude" if norm_backend == "native" else "")).strip() or None
    norm_model = (model or "").strip() or None
    norm_claude_args = _normalize_claude_args(claude_args)

    return {
        "schemaVersion": 1,
        "configured": True,
        "configuredAt": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "defaultRoute": {
            "backend": norm_backend,
            "provider": norm_provider,
            "model": norm_model,
            "note": (note or "").strip(),
        },
        "policies": {
            "delegationMode": delegation_mode or "proactive",
            "permissionMode": permission_mode or "bypassPermissions",
            "usagePolicy": (usage_policy or "").strip(),
            "scenarioOverrides": scenario_overrides or {},
            "claudeArgs": norm_claude_args,
        },
    }


def _is_native_claude_model(model: str) -> bool:
    norm = (model or "").strip().lower()
    return bool(norm) and (norm in NATIVE_CLAUDE_MODEL_ALIASES or norm.startswith("claude-"))


def _infer_backend_for_provider(provider: str | None = None, crouter_path: str | None = None) -> str:
    if provider == "claude":
        return "native"
    resolved_crouter = find_crouter() if crouter_path is None else crouter_path
    return "crouter" if _is_executable_file(resolved_crouter) else "native"


def resolve_effective_route(
    config: dict,
    cli_provider: str | None = None,
    cli_model: str | None = None,
    agent: str | None = None,
    allow_unconfigured: bool = False,
    crouter_path: str | None = None,
) -> tuple:
    """
    Resolve effective (backend, provider, model, permission_mode, route_source) from CLI flags + persisted config.
    Raises RuntimeError("SETUP_REQUIRED") if unconfigured and no explicit override/bypass is given.
    """
    explicit_override = bool(cli_provider or cli_model)
    if config is None and not explicit_override and not allow_unconfigured:
        raise RuntimeError("SETUP_REQUIRED")

    policies = (config or {}).get("policies") or {}
    default_route = (config or {}).get("defaultRoute") or {}
    cfg_perm = policies.get("permissionMode") or "bypassPermissions"

    if explicit_override:
        if cli_provider:
            return _infer_backend_for_provider(cli_provider, crouter_path), cli_provider, cli_model, cfg_perm, "cli-override"
        if _is_native_claude_model(cli_model):
            return "native", "claude", cli_model, cfg_perm, "cli-override"
        inherited_provider = default_route.get("provider")
        backend = default_route.get("backend") or _infer_backend_for_provider(inherited_provider, crouter_path)
        return backend, inherited_provider, cli_model, cfg_perm, "cli-override"

    if config is None:
        return _infer_backend_for_provider(crouter_path=crouter_path), None, None, cfg_perm, "unconfigured-bypass"

    scenario_overrides = policies.get("scenarioOverrides") or {}
    if agent and isinstance(scenario_overrides.get(agent), dict):
        sc = scenario_overrides[agent]
        sc_backend = sc.get("backend") or default_route.get("backend") or _infer_backend_for_provider(crouter_path=crouter_path)
        return (
            sc_backend,
            sc.get("provider", default_route.get("provider")),
            sc.get("model", default_route.get("model")),
            cfg_perm,
            f"config-scenario({agent})",
        )

    return (
        default_route.get("backend", "native"),
        default_route.get("provider"),
        default_route.get("model"),
        cfg_perm,
        "config-default",
    )
