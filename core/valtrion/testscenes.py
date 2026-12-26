"""The temporary scene of a Unity Play Mode test run.

The Unity Test Framework saves the scene its Play Mode tests run in as `Assets/InitTestScene<id>.unity` (with a `.meta` file) and deletes it when
the run ends. An Editor that is killed (a hang, a timeout, a stop) cannot, so the scene stays in the project. The run that started that Editor
removes it.

Only what this run brought is removed: a regular file directly in `Assets`, with exactly the name the framework gives (`<id>` is a tick count, or
a GUID in newer versions), that was not there before Unity started. Scenes that were there before are left alone, whatever their name."""
from __future__ import annotations

import os
import re
import time
from pathlib import Path

_NAME = re.compile(r"InitTestScene(?:\d{18,19}|[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})\.unity(?:\.meta)?")


def present(project: Path) -> frozenset[str] | None:
    """The names of such files now; None when the folder cannot be read (then nothing may be removed later)."""
    try:
        with os.scandir(project / "Assets") as entries:
            return frozenset(entry.name for entry in entries if _NAME.fullmatch(entry.name))
    except OSError:
        return None


def remove_new(project: Path, before: frozenset[str] | None) -> list[str]:
    """Remove the ones that are not in `before`; returns the names that are gone. Call it only when the Unity of the run has ended and
    while the run still holds the project: another run may have a scene of its own there."""
    now = present(project) if before is not None else None
    removed = []
    for name in sorted((now or frozenset()) - (before or frozenset())):
        path = project / "Assets" / name
        for attempt in range(3):  # Windows: a virus scanner may hold a file for a moment
            try:
                if path.is_symlink() or not path.is_file():
                    break
                path.unlink()
                removed.append(name)
                break
            except OSError:
                if attempt < 2:
                    time.sleep(0.2)
    return removed
