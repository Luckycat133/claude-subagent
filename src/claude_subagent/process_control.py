"""Process group signalling, liveness and bounded shutdown."""
import os
import signal
import subprocess
import time


def _is_pid_alive(pid) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _signal_pid_group(pid: int, sig: int):
    if hasattr(os, "killpg"):
        try:
            os.killpg(pid, sig)
            return
        except ProcessLookupError:
            return
        except Exception:
            pass
    try:
        os.kill(pid, sig)
    except Exception:
        pass


def _signal_process_group(proc: subprocess.Popen, sig: int):
    if hasattr(os, "killpg"):
        try:
            os.killpg(proc.pid, sig)
            return
        except ProcessLookupError:
            return
        except Exception:
            pass
    try:
        if sig == signal.SIGKILL:
            proc.kill()
        else:
            proc.terminate()
    except Exception:
        pass


def _pgid_alive(pgid: int) -> bool:
    if not hasattr(os, "killpg"):
        return False
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _terminate_pid_group(pid: int, grace_sec: float = 2.0) -> bool:
    """Best-effort SIGINT -> SIGTERM -> SIGKILL teardown for an externally stopped session PID.

    Returns True only when the process group is confirmed gone. A group that
    survives the final SIGKILL grace window is reported as still alive instead of
    being silently treated as stopped, so callers never mark a live worker dead.
    """
    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGKILL):
        _signal_pid_group(pid, sig)
        deadline = time.monotonic() + grace_sec
        while time.monotonic() < deadline:
            if not _pgid_alive(pid) and not _is_pid_alive(pid):
                return True
            time.sleep(0.05)
    # Give the uninterruptible case one last bounded chance before reporting failure.
    deadline = time.monotonic() + grace_sec
    while time.monotonic() < deadline:
        if not _pgid_alive(pid) and not _is_pid_alive(pid):
            return True
        time.sleep(0.05)
    return not _pgid_alive(pid) and not _is_pid_alive(pid)


def _terminate_process_group(proc: subprocess.Popen, threads: list, grace_sec: float = 3.0):
    """Escalate SIGINT -> SIGTERM -> SIGKILL across the full process group until all members exit."""
    pgid = proc.pid
    for sig, wait_sec in ((signal.SIGINT, grace_sec), (signal.SIGTERM, grace_sec), (signal.SIGKILL, None)):
        _signal_process_group(proc, sig)
        if wait_sec is None:
            try:
                proc.wait()
            except Exception:
                pass
            for t in threads:
                t.join(timeout=2)
            return

        deadline = time.monotonic() + wait_sec
        try:
            proc.wait(timeout=wait_sec)
        except subprocess.TimeoutExpired:
            continue

        while time.monotonic() < deadline:
            for t in threads:
                t.join(timeout=0.05)
            pipes_closed = not any(t.is_alive() for t in threads)
            if pipes_closed and not _pgid_alive(pgid):
                return
            time.sleep(0.05)
