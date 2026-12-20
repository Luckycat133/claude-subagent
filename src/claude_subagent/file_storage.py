"""Atomic JSON persistence, advisory file locks, and workspace/XDG path helpers."""
from __future__ import annotations

import contextlib
import json
import os
import tempfile
from contextlib import contextmanager

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None


def normalize_workspace(cwd: str | None = None) -> str:
    """Return canonical physical path for target workspace binding."""
    return os.path.realpath(cwd or os.getcwd())


def resolve_xdg_path(env_var: str, xdg_var: str, fallback_rel: str, *parts: str) -> str:
    """Resolve an env-overridable XDG path without hardcoded user home assumptions."""
    override = os.environ.get(env_var, "").strip()
    if override:
        return os.path.expanduser(override)
    xdg_root = os.environ.get(xdg_var, "").strip()
    base = os.path.expanduser(xdg_root) if xdg_root else os.path.expanduser(fallback_rel)
    return os.path.join(base, *parts)


@contextmanager
def _file_lock(lock_path: str, exclusive: bool = True):
    os.makedirs(os.path.dirname(os.path.abspath(lock_path)), exist_ok=True)
    if fcntl is None:
        yield
        return
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(lock_path, flags, 0o600)
    try:
        with contextlib.suppress(OSError):
            os.fchmod(fd, 0o600)
        mode = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
        fcntl.flock(fd, mode)
        try:
            yield
        finally:
            with contextlib.suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        with contextlib.suppress(OSError):
            os.close(fd)


def _read_json_dict(path: str):
    """Read a JSON object from `path`, returning None when missing, unreadable, or non-dict."""
    if not os.path.isfile(path):
        return None
    try:
        with open(path, encoding="utf-8") as stream:
            data = json.load(stream)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError, TypeError):
        return None


def _write_json_atomic(path: str, data: dict):
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".tmp_", suffix=".json", dir=parent)
    stream = None
    try:
        os.fchmod(fd, 0o600)
        stream = os.fdopen(fd, "w", encoding="utf-8")
        fd = -1
        json.dump(data, stream, indent=2, ensure_ascii=False)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
        stream.close()
        stream = None
        os.replace(tmp_path, path)
    except Exception:
        if stream is not None:
            with contextlib.suppress(OSError, ValueError):
                stream.close()
        elif fd >= 0:
            with contextlib.suppress(OSError):
                os.close(fd)
        with contextlib.suppress(OSError):
            os.unlink(tmp_path)
        raise
