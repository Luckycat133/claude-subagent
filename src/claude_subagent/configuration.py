"""Persistent route configuration and read-only executable discovery."""
import datetime
import json
import os
import shutil
import subprocess

from . import __version__
from .file_storage import _file_lock, _write_json_atomic

NATIVE_CLAUDE_MODEL_ALIASES = ("sonnet", "opus", "haiku", "fable")


def get_config_path() -> str:
    """Resolve persistent user config path (env override or XDG config dir)."""
    override = os.environ.get("CLAUDE_SUBAGENT_CONFIG", "").strip()
    if override:
        return os.path.expanduser(override)
    xdg_config = os.environ.get("XDG_CONFIG_HOME", "").strip()
    base = os.path.expanduser(xdg_config) if xdg_config else os.path.expanduser("~/.config")
    return os.path.join(base, "claude-subagent", "config.json")


def find_crouter() -> str:
    """Locate optional `crouter` executable unless disabled via CLAUDE_SUBAGENT_NO_CROUTER=1."""
    if os.environ.get("CLAUDE_SUBAGENT_NO_CROUTER", "").strip().lower() in ("1", "true", "yes"):
        return ""
    override = os.environ.get("CLAUDE_SUBAGENT_CROUTER", "").strip()
    if override:
        expanded = os.path.expanduser(override)
        return expanded if (os.path.exists(expanded) and os.access(expanded, os.X_OK)) else ""
    found = shutil.which("crouter")
    if found:
        return found
    local_bin = os.path.expanduser("~/.local/bin/crouter")
    if os.path.exists(local_bin) and os.access(local_bin, os.X_OK):
        return local_bin
    return ""


def find_claude() -> str:
    """Locate the `claude` CLI executable."""
    override = os.environ.get("CLAUDE_SUBAGENT_CLAUDE", "").strip()
    if override:
        return os.path.expanduser(override)
    found = shutil.which("claude")
    if found:
        return found
    local_bin = os.path.expanduser("~/.local/bin/claude")
    if os.path.exists(local_bin) and os.access(local_bin, os.X_OK):
        return local_bin
    return "claude"


def load_config() -> dict:
    """Load persistent configuration dict, or return None if not yet configured."""
    cfg_path = get_config_path()
    if not os.path.isfile(cfg_path):
        return None
    try:
        with open(cfg_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and data.get("configured"):
            return data
    except Exception:
        pass
    return None


def save_config(data: dict) -> str:
    """Atomically save persistent configuration to config.json and return its path."""
    cfg_path = get_config_path()
    with _file_lock(cfg_path + ".lock", exclusive=True):
        _write_json_atomic(cfg_path, data)
    return cfg_path


def reset_config() -> bool:
    """Delete persistent config.json if present."""
    cfg_path = get_config_path()
    if os.path.exists(cfg_path):
        os.unlink(cfg_path)
        return True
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


def discover_environment(crouter_path: str = None, claude_path: str = None) -> dict:
    """Read-only inspection of available Claude CLI, crouter providers/models, agents, and config."""
    resolved_claude = find_claude() if claude_path is None else claude_path
    resolved_crouter = find_crouter() if crouter_path is None else crouter_path

    claude_version = None
    claude_available = False
    try:
        proc = subprocess.run(
            [resolved_claude, "--version"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=5,
        )
        if proc.returncode == 0:
            claude_available = True
            claude_version = proc.stdout.strip().splitlines()[0] if proc.stdout.strip() else "unknown"
    except Exception:
        pass

    crouter_info = {"installed": False, "path": None, "activeSelection": None, "providers": []}
    if resolved_crouter and os.path.exists(resolved_crouter) and os.access(resolved_crouter, os.X_OK):
        crouter_info["installed"] = True
        crouter_info["path"] = resolved_crouter
        try:
            u_proc = subprocess.run(
                [resolved_crouter, "use"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=5,
            )
            if u_proc.returncode == 0 and u_proc.stdout.strip():
                crouter_info["activeSelection"] = u_proc.stdout.strip().splitlines()[0]
        except Exception:
            pass
        try:
            l_proc = subprocess.run(
                [resolved_crouter, "list"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=5,
            )
            if l_proc.returncode == 0:
                crouter_info["providers"] = _parse_crouter_list(l_proc.stdout)
        except Exception:
            pass

    agents = []
    agents_dir = os.path.expanduser("~/.claude/agents")
    if os.path.isdir(agents_dir):
        for fname in sorted(os.listdir(agents_dir)):
            if fname.endswith(".md"):
                agents.append(fname[:-3])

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


def format_discovery_report(env_info: dict) -> str:
    """Format human/agent-readable discovery summary."""
    lines = ["### claude-subagent Environment Discovery"]
    lines.append(f"- **Config Path**: `{env_info['configPath']}` (configured: `{env_info['configured']}`)")
    cl = env_info["claude"]
    ver_suffix = f", {cl['version']}" if cl.get("version") else ""
    lines.append(
        f"- **Claude Code CLI**: {'available' if cl['available'] else 'NOT FOUND'} "
        f"(`{cl['path']}`{ver_suffix})"
    )
    cr = env_info["crouter"]
    if cr["installed"]:
        lines.append(
            f"- **crouter**: installed (`{cr['path']}` | current `crouter use`: `{cr.get('activeSelection') or 'unset'}`)"
        )
        if cr["providers"]:
            lines.append("- **Configured crouter Providers & Default Models**:")
            for p in cr["providers"]:
                lines.append(
                    f"  - `{p['provider']}` ({p['status']}, auth={p['auth']}) → `{p['defaultModel']}`"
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
    lines = [
        "### [claude-subagent: SETUP_REQUIRED]",
        "No persistent subagent configuration found yet. Before running subagents, ask the user which model/route "
        "and delegation/usage policy to save as the persistent default (subsequent runs will automatically use it "
        "unless explicitly overridden).",
        "",
        format_discovery_report(env_info),
        "",
        "**How to persist the user's choice:**",
        "```bash",
        "# Example 1 (native Claude Code directly, no crouter required):",
        "claude-subagent setup --backend native --provider claude --delegation-mode proactive",
        "",
        "# Example 2 (paired with crouter):",
        "claude-subagent setup \\",
        "  --backend crouter \\",
        "  --provider openrouter \\",
        "  --model <model-id> \\",
        "  --delegation-mode proactive \\",
        "  --usage-policy \"<optional user rules or reminders>\"",
        "```",
        "",
        "*(Or pass explicit `--provider`/`-m`, or `--allow-unconfigured` for a one-off bypass.)*",
    ]
    return "\n".join(lines)


def build_config_payload(
    backend: str,
    provider: str = None,
    model: str = None,
    delegation_mode: str = "proactive",
    usage_policy: str = None,
    scenario_overrides: dict = None,
    permission_mode: str = "bypassPermissions",
    note: str = None,
    strict_mcp: bool = True,
) -> dict:
    """Create normalized schemaVersion=1 config dict."""
    norm_backend = (backend or "native").strip().lower()
    if norm_backend not in ("crouter", "native"):
        raise ValueError(f"Unsupported backend: {backend}")

    norm_provider = (provider or ("claude" if norm_backend == "native" else "")).strip() or None
    norm_model = (model or "").strip() or None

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
            "strictMcp": bool(strict_mcp),
            "usagePolicy": (usage_policy or "").strip(),
            "scenarioOverrides": scenario_overrides or {},
        },
    }


def _is_native_claude_model(model: str) -> bool:
    norm = (model or "").strip().lower()
    if not norm:
        return False
    return norm in NATIVE_CLAUDE_MODEL_ALIASES or norm.startswith("claude-")


def resolve_effective_route(
    config: dict,
    cli_provider: str = None,
    cli_model: str = None,
    agent: str = None,
    allow_unconfigured: bool = False,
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
            backend = "native" if cli_provider == "claude" else ("crouter" if find_crouter() else "native")
            return backend, cli_provider, cli_model, cfg_perm, "cli-override"

        # -m/--model without --provider: auto-route native Claude aliases/models, else inherit default provider
        if _is_native_claude_model(cli_model):
            return "native", "claude", cli_model, cfg_perm, "cli-override"

        inherited_provider = default_route.get("provider")
        inherited_backend = default_route.get("backend")
        if inherited_backend:
            backend = inherited_backend
        else:
            backend = "native" if inherited_provider == "claude" else ("crouter" if find_crouter() else "native")
        return backend, inherited_provider, cli_model, cfg_perm, "cli-override"

    if config is None:
        backend = "crouter" if find_crouter() else "native"
        return backend, None, None, cfg_perm, "unconfigured-bypass"

    scenario_overrides = policies.get("scenarioOverrides") or {}

    if agent and agent in scenario_overrides and isinstance(scenario_overrides[agent], dict):
        sc = scenario_overrides[agent]
        sc_backend = sc.get("backend") or default_route.get("backend") or ("crouter" if find_crouter() else "native")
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
