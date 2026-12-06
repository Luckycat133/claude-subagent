"""Install a checkout's Skill without deleting its source or previous working copy."""

import os
import shutil
import sys
import tempfile
from pathlib import Path

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None


def install_skill(source, directory):
    source = Path(source).resolve(strict=True)
    parent = Path(directory).resolve()
    target = parent / source.name
    resolved = target.resolve()
    if resolved == source:
        return
    if source in resolved.parents or resolved in source.parents:
        raise ValueError(f"Skill destination overlaps its source: {target}")

    parent.mkdir(parents=True, exist_ok=True)
    # Serialize installers using the same destination, including directory aliases.
    directory_fd = os.open(parent, os.O_RDONLY) if fcntl is not None else None
    try:
        if directory_fd is not None:
            fcntl.flock(directory_fd, fcntl.LOCK_EX)
        with tempfile.TemporaryDirectory(prefix=".skill-install-", dir=parent) as stage:
            replacement = Path(stage) / "new"
            previous = Path(stage) / "previous"
            shutil.copytree(source, replacement)
            if os.path.lexists(target):
                if not (target / "SKILL.md").is_file():
                    raise ValueError(f"Existing destination has no SKILL.md: {target}")
                target.rename(previous)
            try:
                replacement.rename(target)
            except BaseException:
                if os.path.lexists(previous):
                    previous.rename(target)
                raise
    finally:
        if directory_fd is not None:
            os.close(directory_fd)


def main(argv=None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) < 2:
        sys.exit("Usage: install_skill.py <source_skill_dir> <dest_dir> [...]")
    try:
        source = Path(args[0])
        for directory in dict.fromkeys(Path(arg).resolve() for arg in args[1:] if arg):
            install_skill(source, directory)
            print(f"Installed skill: {directory / source.name}")
        return 0
    except (OSError, ValueError) as error:
        sys.exit(str(error))


if __name__ == "__main__":
    raise SystemExit(main())
