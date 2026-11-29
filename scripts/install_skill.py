"""Install a checkout's Skill without deleting its source or previous working copy."""

import fcntl
import os
from pathlib import Path
import shutil
import sys
import tempfile


def install_skill(source, directory):
    source = source.resolve(strict=True)
    parent = directory.resolve()
    target = parent / source.name
    resolved = target.resolve()
    if resolved == source:
        return
    if source in resolved.parents or resolved in source.parents:
        raise ValueError(f"Skill destination overlaps its source: {target}")

    parent.mkdir(parents=True, exist_ok=True)
    # Serialize installers using the same destination, including directory aliases.
    directory_fd = os.open(parent, os.O_RDONLY)
    try:
        fcntl.flock(directory_fd, fcntl.LOCK_EX)
        with tempfile.TemporaryDirectory(prefix='.skill-install-', dir=parent) as stage:
            replacement = Path(stage) / 'new'
            previous = Path(stage) / 'previous'
            shutil.copytree(source, replacement)
            if os.path.lexists(target):
                if not (target / 'SKILL.md').is_file():
                    raise ValueError(f"Existing destination has no SKILL.md: {target}")
                target.rename(previous)
            try:
                replacement.rename(target)
            except BaseException:
                if os.path.lexists(previous):
                    previous.rename(target)
                raise
    finally:
        os.close(directory_fd)


if __name__ == '__main__':
    try:
        source = Path(sys.argv[1])
        for directory in dict.fromkeys(Path(arg).resolve() for arg in sys.argv[2:] if arg):
            install_skill(source, directory)
            print(f"Installed skill: {directory / source.name}")
    except (OSError, ValueError) as error:
        sys.exit(str(error))
