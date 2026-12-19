"""Process group signalling, liveness, bounded shutdown, and streaming execution."""
from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import threading
import time


def _is_valid_pid(pid) -> bool:
    """Return True only for strictly positive integer PIDs (excluding bool subclasses)."""
    return type(pid) is int and pid > 0


def _read_linux_proc_stat(pid: int):
    """Return (state_char, pgrp_int) from `/proc/<pid>/stat` on Linux, or None if unavailable."""
    stat_path = f"/proc/{pid}/stat"
    if not os.path.isfile(stat_path):
        return None
    try:
        with open(stat_path, encoding="utf-8", errors="replace") as stream:
            raw = stream.read()
        rparen = raw.rfind(")")
        fields = raw[rparen + 2:].split() if rparen != -1 else []
        return (fields[0], int(fields[2])) if len(fields) >= 3 else None
    except (OSError, ValueError):
        return None


def _probe_os_kill(kill_fn, target: int) -> bool:
    try:
        kill_fn(target, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _is_pid_alive(pid) -> bool:
    if not _is_valid_pid(pid) or not _probe_os_kill(os.kill, pid):
        return False
    stat_info = _read_linux_proc_stat(pid)
    return not (stat_info is not None and stat_info[0] == "Z")


def _pgid_alive(pgid: int) -> bool:
    if not _is_valid_pid(pgid) or not hasattr(os, "killpg") or not _probe_os_kill(os.killpg, pgid):
        return False
    if os.path.isdir("/proc"):
        matched_any = False
        with contextlib.suppress(OSError, ValueError):
            for name in os.listdir("/proc"):
                if not name.isdigit():
                    continue
                stat_info = _read_linux_proc_stat(int(name))
                if stat_info is None or stat_info[1] != pgid:
                    continue
                matched_any = True
                if stat_info[0] != "Z":
                    return True
            if matched_any:
                return False
    return True


def _try_killpg(pgid: int, sig: int) -> bool:
    if not _is_valid_pid(pgid) or pgid <= 1 or not hasattr(os, "killpg"):
        return False
    try:
        os.killpg(pgid, sig)
        return True
    except ProcessLookupError:
        return True
    except PermissionError:
        return False
    except OSError:
        return False


def _signal_pid_group(pid: int, sig: int):
    if not _is_valid_pid(pid) or pid <= 1:
        return
    if not _try_killpg(pid, sig):
        with contextlib.suppress(OSError):
            os.kill(pid, sig)


def _signal_process_group(proc: subprocess.Popen, sig: int):
    if not _is_valid_pid(proc.pid) or proc.pid <= 1:
        return
    if not _try_killpg(proc.pid, sig):
        with contextlib.suppress(OSError):
            proc.kill() if sig == signal.SIGKILL else proc.terminate()


def _wait_until_group_gone(pid: int, grace_sec: float) -> bool:
    deadline = time.monotonic() + grace_sec
    while time.monotonic() < deadline:
        if not _pgid_alive(pid) and not _is_pid_alive(pid):
            return True
        time.sleep(0.05)
    return not _pgid_alive(pid) and not _is_pid_alive(pid)


def _terminate_pid_group(pid: int, grace_sec: float = 2.0) -> bool:
    """Escalate SIGINT -> SIGTERM -> SIGKILL for a session PID; return True iff confirmed gone."""
    if not _is_valid_pid(pid) or pid <= 1:
        return False
    bounded_grace = max(0.0, min(float(grace_sec), 30.0))
    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGKILL):
        _signal_pid_group(pid, sig)
        if _wait_until_group_gone(pid, bounded_grace):
            return True
    return _wait_until_group_gone(pid, bounded_grace)


def _terminate_process_group(proc: subprocess.Popen, threads: list, grace_sec: float = 3.0):
    """Escalate SIGINT -> SIGTERM -> SIGKILL across the full process group until all members exit."""
    pgid = proc.pid
    for sig, wait_sec in ((signal.SIGINT, grace_sec), (signal.SIGTERM, grace_sec), (signal.SIGKILL, None)):
        _signal_process_group(proc, sig)
        if wait_sec is None:
            with contextlib.suppress(subprocess.SubprocessError, OSError):
                proc.wait()
            for thread in threads:
                thread.join(timeout=2)
            return

        deadline = time.monotonic() + wait_sec
        try:
            proc.wait(timeout=wait_sec)
        except subprocess.TimeoutExpired:
            continue

        while time.monotonic() < deadline:
            for thread in threads:
                thread.join(timeout=0.05)
            if not any(thread.is_alive() for thread in threads) and not _pgid_alive(pgid):
                return
            time.sleep(0.05)


def _drain_stream(stream, chunks: list, on_line=None):
    try:
        for line in iter(stream.readline, ""):
            chunks.append(line)
            if on_line is not None:
                with contextlib.suppress(Exception):
                    on_line(line)
    finally:
        with contextlib.suppress(OSError, ValueError):
            stream.close()


def run_subprocess_streaming(
    cmd,
    cwd,
    timeout: int | None = None,
    on_line=None,
    on_start=None,
):
    """Launch cmd in its own process group, streaming stdout lines while avoiding pipe deadlocks."""
    env = os.environ.copy()
    env.pop("TMUX", None)
    env.pop("TMUX_PANE", None)
    effective_timeout = timeout if (timeout is not None and timeout > 0) else None
    popen_kwargs = {
        "cwd": cwd,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "bufsize": 1,
        "env": env,
    }
    if os.name != "nt":
        popen_kwargs["start_new_session"] = True

    proc = subprocess.Popen(cmd, **popen_kwargs)
    stdout_chunks, stderr_chunks = [], []
    t_out = threading.Thread(target=_drain_stream, args=(proc.stdout, stdout_chunks, on_line), daemon=True)
    t_err = threading.Thread(target=_drain_stream, args=(proc.stderr, stderr_chunks), daemon=True)
    threads = [t_out, t_err]

    timed_out = False
    try:
        if on_start is not None:
            with contextlib.suppress(Exception):
                on_start(proc.pid)
        t_out.start()
        t_err.start()
        try:
            proc.wait(timeout=effective_timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            _terminate_process_group(proc, threads, grace_sec=3.0)
    finally:
        if proc.poll() is None:
            _terminate_process_group(proc, threads, grace_sec=2.0)
        for thread in threads:
            if thread.is_alive():
                thread.join(timeout=5)

    stdout_text, stderr_text = "".join(stdout_chunks), "".join(stderr_chunks)
    if timed_out:
        return (
            -1,
            stdout_text,
            f"{stderr_text}\n[claude-subagent] Timed out after {timeout}s; terminated subprocess group.",
        )
    return proc.returncode, stdout_text, stderr_text


def run_subprocess_safely(cmd, cwd, timeout: int | None = None):
    """Launch cmd in its own process group; strip TMUX so tmux hooks never fire for headless runs."""
    return run_subprocess_streaming(cmd, cwd, timeout=timeout)
