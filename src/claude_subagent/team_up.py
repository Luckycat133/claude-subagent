"""Declarative single-command team fan-out (`claude-subagent team up`)."""
from __future__ import annotations

import json
import os
import sys

from .configuration import EFFORT_LEVELS
from .team_store import _parse_csv_list, get_team_dir, validate_team_identifier


def load_team_spec(source: str) -> dict:
    """Load a team JSON specification from stdin (`-`), an inline JSON object, or a file path."""
    if not source or not str(source).strip():
        raise ValueError("Team spec source is empty.")
    src = str(source).strip()
    if src == "-":
        raw = sys.stdin.read()
        label = "stdin"
    elif src.startswith("{"):
        raw = src
        label = "inline JSON"
    else:
        if not os.path.isfile(src):
            raise ValueError(f"Team spec file not found: {src}")
        try:
            with open(src, encoding="utf-8") as stream:
                raw = stream.read()
        except OSError as exc:
            raise ValueError(f"Failed to read team spec '{src}': {exc}") from exc
        label = src

    try:
        parsed = json.loads(raw)
    except ValueError as exc:
        raise ValueError(f"Invalid JSON in team spec ({label}): {exc}") from exc
    if not isinstance(parsed, dict):
        raise ValueError(f"Team spec ({label}) must be a JSON object.")
    return parsed


def _normalize_string_list(value, *, label: str) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return _parse_csv_list([value])
    if isinstance(value, list):
        items: list[str] = []
        for entry in value:
            if not isinstance(entry, str):
                raise ValueError(f"Field '{label}' entries must be strings.")
            items.extend(_parse_csv_list([entry]))
        return items
    raise ValueError(f"Field '{label}' must be a string or list of strings.")


def _serialize_json_or_str(value, *, label: str) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        return value.strip() or None
    if isinstance(value, dict):
        return json.dumps(value, ensure_ascii=False)
    raise ValueError(f"Field '{label}' must be a JSON object or string path.")


def validate_team_spec(spec: dict) -> dict:
    """Validate and normalize a team spec upfront before mutating any workspace state."""
    if not isinstance(spec, dict):
        raise ValueError("Team spec must be a JSON object.")

    raw_name = spec.get("name")
    if not isinstance(raw_name, str) or not raw_name.strip():
        raise ValueError("Team spec requires a non-empty string 'name'.")
    team_name = validate_team_identifier(raw_name.strip(), label="team name")

    raw_goal = spec.get("goal", "")
    if raw_goal is None:
        raw_goal = ""
    if not isinstance(raw_goal, str):
        raise ValueError("Team spec 'goal' must be a string.")
    goal = raw_goal.strip()

    protect = _normalize_string_list(spec.get("protect"), label="protect")

    raw_members = spec.get("members")
    if not isinstance(raw_members, list) or not raw_members:
        raise ValueError("Team spec requires a non-empty 'members' list.")

    seen_names: set[str] = set()
    members: list[dict] = []
    for idx, item in enumerate(raw_members):
        if not isinstance(item, dict):
            raise ValueError(f"Member entry #{idx + 1} must be a JSON object.")
        raw_mname = item.get("name")
        if not isinstance(raw_mname, str) or not raw_mname.strip():
            raise ValueError(f"Member entry #{idx + 1} requires a non-empty string 'name'.")
        mname = validate_team_identifier(raw_mname.strip(), label="member name")
        if mname in seen_names:
            raise ValueError(f"Duplicate member name in team spec: '{mname}'.")
        seen_names.add(mname)

        prompt = item.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip():
            raise ValueError(f"Member '{mname}' requires a non-empty string 'prompt'.")

        effort = item.get("effort")
        if effort is not None and (not isinstance(effort, str) or effort not in EFFORT_LEVELS):
            raise ValueError(f"Member '{mname}' has invalid effort '{effort}'. Expected one of: {', '.join(EFFORT_LEVELS)}.")

        worktree = item.get("worktree", False)
        if not isinstance(worktree, (bool, str)):
            raise ValueError(f"Member '{mname}' field 'worktree' must be a boolean or branch name string.")
        if isinstance(worktree, str):
            worktree = worktree.strip() or False

        owns = _normalize_string_list(item.get("owns"), label=f"members[{mname}].owns")
        readonly = bool(item.get("readonly", False))
        role = item.get("role")
        if role is not None and not isinstance(role, str):
            raise ValueError(f"Member '{mname}' field 'role' must be a string.")
        model = item.get("model")
        if model is not None and not isinstance(model, str):
            raise ValueError(f"Member '{mname}' field 'model' must be a string.")
        provider = item.get("provider")
        if provider is not None and not isinstance(provider, str):
            raise ValueError(f"Member '{mname}' field 'provider' must be a string.")
        agent = item.get("agent")
        if agent is not None and not isinstance(agent, str):
            raise ValueError(f"Member '{mname}' field 'agent' must be a string.")

        members.append({
            "name": mname,
            "prompt": prompt.strip(),
            "role": role.strip() if isinstance(role, str) and role.strip() else None,
            "owns": owns,
            "worktree": worktree,
            "readonly": readonly,
            "model": model.strip() if isinstance(model, str) and model.strip() else None,
            "provider": provider.strip() if isinstance(provider, str) and provider.strip() else None,
            "effort": effort,
            "agent": agent.strip() if isinstance(agent, str) and agent.strip() else None,
            "agents": _serialize_json_or_str(item.get("agents"), label=f"members[{mname}].agents"),
            "jsonSchema": _serialize_json_or_str(item.get("jsonSchema"), label=f"members[{mname}].jsonSchema"),
        })

    return {
        "name": team_name,
        "goal": goal,
        "protect": protect,
        "members": members,
    }


def build_spawn_argv(
    team_name: str,
    member: dict,
    cwd: str,
    *,
    dry_run: bool = False,
    quiet: bool = False,
    as_json: bool = False,
) -> list[str]:
    """Construct `team spawn` CLI argv for one validated member spec."""
    argv = [team_name, member["name"], "-C", cwd]
    if member.get("role"):
        argv.extend(["--role", member["role"]])
    if member.get("owns"):
        argv.extend(["--owns", ",".join(member["owns"])])
    wt = member.get("worktree")
    if isinstance(wt, str) and wt:
        argv.extend(["-w", wt])
    elif wt is True:
        argv.append("-w")
    if member.get("readonly"):
        argv.append("--readonly")
    if member.get("model"):
        argv.extend(["-m", member["model"]])
    if member.get("provider"):
        argv.extend(["--provider", member["provider"]])
    if member.get("effort"):
        argv.extend(["--effort", member["effort"]])
    if member.get("agent"):
        argv.extend(["--agent", member["agent"]])
    if member.get("agents"):
        argv.extend(["--agents", member["agents"]])
    if member.get("jsonSchema"):
        argv.extend(["--json-schema", member["jsonSchema"]])
    if dry_run:
        argv.append("--dry-run")
    else:
        argv.append("--bg")
    if quiet:
        argv.append("--quiet")
    if as_json:
        argv.append("--json")
    argv.extend(["-p", member["prompt"]])
    return argv


def run_team_up(
    spec: dict,
    cwd: str,
    *,
    replace: bool = False,
    dry_run: bool = False,
    wait: bool = False,
    watch: bool = False,
    timeout: float | None = None,
    quiet: bool = False,
    as_json: bool = False,
) -> int:
    """Validate spec, initialize team, fan out all members in parallel, and optionally wait/watch."""
    from . import cli, teams

    if watch and as_json:
        return cli._print_cli_error(
            "Error: --watch cannot be combined with --json (use --wait --json instead).",
            as_json=True,
        )

    try:
        norm = validate_team_spec(spec)
    except ValueError as exc:
        return cli._print_cli_error(f"Error: {exc}", as_json=as_json)

    target_cwd = cli.normalize_workspace(cwd)
    if not os.path.isdir(target_cwd):
        return cli._print_cli_error(f"Error: Target directory does not exist: {target_cwd}", as_json=as_json)

    team_name = norm["name"]
    if dry_run:
        member_plans = []
        for member in norm["members"]:
            wt = member.get("worktree")
            eff_wt = f"{team_name}-{member['name']}" if wt is True else (wt or None)
            member_plans.append({
                "member": member["name"],
                "role": member.get("role") or ("readonly" if member.get("readonly") else "worker"),
                "owns": member.get("owns") or [],
                "worktree": eff_wt,
                "readonly": bool(member.get("readonly")),
                "model": member.get("model"),
                "provider": member.get("provider"),
                "argv": build_spawn_argv(team_name, member, target_cwd, dry_run=True, quiet=quiet),
            })
        payload = {
            "ok": True,
            "dryRun": True,
            "cwd": target_cwd,
            "team": team_name,
            "goal": norm["goal"],
            "protect": norm["protect"],
            "wait": bool(wait),
            "watch": bool(watch),
            "members": member_plans,
        }
        if as_json:
            print(cli._dump_json(payload))
        else:
            print(f"Dry-run `team up` for `{team_name}` in {target_cwd} ({len(member_plans)} member(s)):")
            if norm["goal"]:
                print(f"  Goal: {norm['goal']}")
            if norm["protect"]:
                print(f"  Protected: {', '.join(norm['protect'])}")
            for mp in member_plans:
                wt_label = mp["worktree"] or "shared"
                owns_label = ", ".join(mp["owns"]) or "*"
                print(f"  - {mp['member']} ({mp['role']}) | wt={wt_label} | owns={owns_label}")
        return 0

    init_argv = [team_name, "-C", target_cwd]
    if norm["goal"]:
        init_argv.extend(["--goal", norm["goal"]])
    if norm["protect"]:
        init_argv.extend(["--protect", ",".join(norm["protect"])])
    if replace:
        init_argv.append("--replace")
    if as_json:
        init_argv.append("--json")

    # Capture internal stdout when as_json=True so we emit a single clean JSON object at the end.
    import io
    from contextlib import redirect_stdout

    if as_json:
        buf = io.StringIO()
        with redirect_stdout(buf):
            init_rc = teams._cmd_init(init_argv)
        if init_rc != 0:
            print(buf.getvalue().strip())
            return init_rc
    else:
        init_rc = teams._cmd_init(init_argv)
        if init_rc != 0:
            return init_rc

    spawned: list[dict] = []
    errors: list[dict] = []
    for member in norm["members"]:
        s_argv = build_spawn_argv(team_name, member, target_cwd, dry_run=False, quiet=quiet, as_json=as_json)
        if as_json:
            buf = io.StringIO()
            with redirect_stdout(buf):
                s_rc = teams._cmd_spawn(s_argv)
            raw_out = buf.getvalue().strip()
            parsed = None
            try:
                parsed = json.loads(raw_out) if raw_out else None
            except ValueError:
                parsed = {"raw": raw_out}
            if s_rc == 0:
                spawned.append({"member": member["name"], "ok": True, "data": parsed})
            else:
                errors.append({"member": member["name"], "exitCode": s_rc, "data": parsed})
        else:
            s_rc = teams._cmd_spawn(s_argv)
            if s_rc == 0:
                spawned.append({"member": member["name"], "ok": True})
            else:
                errors.append({"member": member["name"], "exitCode": s_rc})

    if errors:
        team_dir = get_team_dir(target_cwd, team_name)
        if as_json:
            print(cli._dump_json({"ok": False, "team": team_name, "teamDir": team_dir, "spawned": spawned, "errors": errors}))
        else:
            ok_names = ", ".join(s["member"] for s in spawned) or "none"
            err_names = ", ".join(e["member"] for e in errors)
            print(
                f"Error: `team up` partially failed for `{team_name}` (spawned: {ok_names}; failed: {err_names}). "
                f"Run `claude-subagent team stop {team_name} -C {target_cwd}` to halt running members."
            )
        return 1

    if watch:
        from . import team_watch

        team_dir = get_team_dir(target_cwd, team_name)
        return team_watch.run_team_watch(team_dir, timeout=timeout)

    if wait:
        wait_argv = [team_name, "-C", target_cwd]
        if timeout is not None:
            wait_argv.extend(["--timeout", str(timeout)])
        if as_json:
            wait_argv.append("--json")
        return teams._cmd_wait(wait_argv)

    if as_json:
        print(cli._dump_json({"ok": True, "team": team_name, "cwd": target_cwd, "spawned": spawned}))
    return 0
