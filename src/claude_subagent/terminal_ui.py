"""TTY-safe ANSI styling helpers for CLI output."""
from __future__ import annotations

import os
import sys

_RESET = "\033[0m"


def use_color(stream=None) -> bool:
    """Return whether ANSI SGR escape codes should be emitted for `stream`."""
    no_color = os.environ.get("NO_COLOR")
    if no_color is not None and no_color != "":
        return False
    force_color = os.environ.get("FORCE_COLOR")
    if force_color is not None and force_color != "" and force_color != "0":
        return True
    target = sys.stdout if stream is None else stream
    isatty = getattr(target, "isatty", None)
    if not callable(isatty):
        return False
    return bool(isatty())


def style(text: str, *codes: str, enabled: bool | None = None) -> str:
    """Apply SGR codes to `text` when color is enabled."""
    if not text or not codes:
        return text
    active = use_color() if enabled is None else bool(enabled)
    if not active:
        return text
    prefix = "".join(f"\033[{code}m" if not str(code).startswith("\033[") else str(code) for code in codes)
    return f"{prefix}{text}{_RESET}"


def ok(text: str, *, enabled: bool | None = None) -> str:
    return style(text, "32", enabled=enabled)


def err(text: str, *, enabled: bool | None = None) -> str:
    return style(text, "31", enabled=enabled)


def warn(text: str, *, enabled: bool | None = None) -> str:
    return style(text, "33", enabled=enabled)


def info(text: str, *, enabled: bool | None = None) -> str:
    return style(text, "36", enabled=enabled)


def dim(text: str, *, enabled: bool | None = None) -> str:
    return style(text, "2", enabled=enabled)


def bold(text: str, *, enabled: bool | None = None) -> str:
    return style(text, "1", enabled=enabled)
