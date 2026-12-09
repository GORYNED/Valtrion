"""The application id of a run stage, read from the Unity project instead of a literal in every pipeline file (#184).

The id has one owner: the Player Settings of the Unity project that Valtrion builds and installs (`applicationIdentifier` in
`ProjectSettings/ProjectSettings.asset`, one entry per build target group). A run stage may leave `args.app` out, or set it to
`@project.bundleId`; it then takes the id of the stage's platform from the project the pipeline runs on (the checkout of the commit
under test). A literal `args.app` is used as it is.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Mapping

REFERENCE = "@project.bundleId"
SETTINGS = Path("ProjectSettings") / "ProjectSettings.asset"
#: The key of `applicationIdentifier` for each platform that launches an application by its id. The Windows player and the Editor
#: have no bundle id to launch by (a Windows run names the player's folder or product, the Editor platform a test assembly).
GROUPS = {"ios": "iPhone", "android": "Android", "macos": "Standalone"}
_BLOCK = re.compile(r"^(?P<indent> *)applicationIdentifier:[ \t]*(?P<inline>.*?)\s*$")
_ENTRY = re.compile(r"^(?P<indent> +)(?P<key>[A-Za-z0-9_]+):[ \t]*(?P<value>.*?)\s*$")
_VALID = re.compile(r"^[A-Za-z0-9_.\-]+$")


def wants_project_id(args: Mapping[str, Any]) -> bool:
    """Whether the stage takes its application id from the project: `args.app` is missing, empty or the reference."""
    value = args.get("app")
    return value is None or (isinstance(value, str) and value.strip() in ("", REFERENCE))


def read(project: Path, platform: str) -> tuple[str | None, str | None]:
    """(the application id of `platform`, None) or (None, why there is none)."""
    group = GROUPS.get(platform)
    if group is None:
        return None, (f"the application id cannot be taken from the project for the {platform} platform "
                      f"(only {', '.join(sorted(GROUPS))}); give args.app")
    try:
        text = (project / SETTINGS).read_text(encoding="utf-8", errors="replace")
    except OSError as error:
        return None, f"the application id cannot be read: {project / SETTINGS} is not readable ({error.strerror or error})"
    lines = text.splitlines()
    for position, line in enumerate(lines):
        block = _BLOCK.match(line)
        if block is None:
            continue
        if block["inline"] and block["inline"] != "{}":
            break
        for entry in lines[position + 1:]:
            if not entry.strip():
                continue
            found = _ENTRY.match(entry)
            if found is None or len(found["indent"]) <= len(block["indent"]):
                break
            if found["key"] == group:
                value = found["value"].strip().strip("'\"")
                if not value:
                    break
                if not _VALID.fullmatch(value):
                    return None, (f"the application id of {platform} in {SETTINGS} ({value!r}) is not an identifier "
                                  "(letters, digits, '.', '_' and '-')")
                return value, None
        break
    return None, (f"the project has no application id for {platform}: applicationIdentifier.{group} is not set in {SETTINGS} "
                  "(Player Settings > Other Settings > Identification); set it there or give args.app")
