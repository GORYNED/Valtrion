"""The Git registration of a checkout that hangs off a mirror (#182).

A checkout made with `git worktree add` is a folder with a `.git` file (`gitdir: <mirror>/worktrees/<name>`) and a registration folder
`<mirror>/worktrees/<name>` in the mirror. `git worktree prune`, which Valtrion runs in every mirror after it removes a job directory or a
scratch copy, deletes a registration it takes for stale, and the checkout then stops being a Git working tree although its files stay.

So Valtrion locks every registration it adds (`git worktree add --lock`; `git worktree prune` skips a locked one) and unlocks it only when
it removes the checkout itself. A lock whose checkout is gone for good (a crash before the removal finished) is released by the next prune
once it is `ORPHAN_LOCK_SEC` old. This module reads the pointer file and the lock; it never runs Git.
"""

from __future__ import annotations

import time
from pathlib import Path

#: The reason Valtrion writes into the lock of a registration; only a lock with this reason is ever released by Valtrion.
LOCK_REASON = "valtrion checkout in use"
#: A lock whose checkout folder is missing is released by a prune once it is this old (a removal in progress is far shorter).
ORPHAN_LOCK_SEC = 3600.0
_PREFIX = "gitdir:"


def registration_of(checkout: Path) -> Path | None:
    """The registration folder `<mirror>/worktrees/<name>` that `checkout/.git` points to, or None (no such file, not a linked
    worktree, the folder is gone)."""
    try:
        text = (checkout / ".git").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    pointer = _pointer(text)
    if pointer is None or not pointer.is_dir():
        return None
    return pointer


def _pointer(text: str) -> Path | None:
    first = text.strip().splitlines()[0].strip() if text.strip() else ""
    if not first.startswith(_PREFIX):
        return None
    target = first[len(_PREFIX):].strip()
    if not target:
        return None
    path = Path(target)
    if path.parent.name != "worktrees":
        return None
    return path


def lost_registration(folder: Path) -> str | None:
    """Why `folder` is not a Git working tree although it looks like a linked worktree: its `.git` file points to a registration that
    no longer exists in the mirror. None when the file is absent, is a folder, or the registration is there."""
    start = folder
    for candidate in (start, *start.parents):
        entry = candidate / ".git"
        try:
            if not entry.is_file():
                if entry.exists():
                    return None  # an ordinary repository
                continue
            text = entry.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None
        pointer = _pointer(text)
        if pointer is None or pointer.is_dir():
            return None
        return (f"the Git worktree registration of this checkout is gone: {entry} points to {pointer}, which does not exist in its mirror "
                f"({pointer.parent.parent}); the files are still there, but the folder is no longer a Git working tree "
                "(something ran `git worktree prune` in the mirror, see prune.log in the work root); make a new checkout")
    return None


def unlock(registration: Path | None) -> bool:
    """Remove the lock Valtrion put on `registration`. Only a lock with Valtrion's reason is touched. Returns whether one was removed."""
    if registration is None:
        return False
    marker = registration / "locked"
    try:
        if marker.read_text(encoding="utf-8", errors="replace").strip() != LOCK_REASON:
            return False
        marker.unlink()
    except OSError:
        return False
    return True


def release_orphans(mirror: Path, now: float | None = None, max_age_sec: float = ORPHAN_LOCK_SEC) -> list[str]:
    """Unlock the registrations of `mirror` that Valtrion locked, whose checkout folder is gone and whose lock is older than
    `max_age_sec`. Returns their names."""
    moment = time.time() if now is None else now
    released: list[str] = []
    try:
        entries = sorted((mirror / "worktrees").iterdir())
    except OSError:
        return released
    for registration in entries:
        try:
            pointer = (registration / "gitdir").read_text(encoding="utf-8", errors="replace").strip()
            age = moment - (registration / "locked").stat().st_mtime
        except OSError:
            continue
        if not pointer or age < max_age_sec or (Path(pointer).exists()):
            continue
        if unlock(registration):
            released.append(registration.name)
    return released
