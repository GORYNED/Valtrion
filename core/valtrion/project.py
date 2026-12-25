"""Project discovery (`valtrion.json`) and the compatibility check between the core and the Unity package of a project.

`tools/valtrion/valtrion.json` names the Unity project: `{"unityProject": "<path relative to that file>"}`. It holds no other key. The
build profiles are `tools/valtrion/profiles.json`. Valtrion's own configuration is read from no other place. The CLI finds `valtrion.json` by walking up
from the working directory. `--project-dir` and the `GDV_UNITY_PROJECT` environment variable override it, in that order.
`compat.json` maps Unity package versions to the range of core versions that supports them.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, Mapping

from . import __version__

PROJECT_FOLDER = Path("tools") / "valtrion"
PROJECT_FILE = "valtrion.json"
PROFILES_FILE = "profiles.json"
PROJECT_ENV = "GDV_UNITY_PROJECT"
UNITY_PACKAGE = "com.goryned.valtrion.unity"

_SEMVER = re.compile(r"^(\d+)\.(\d+)\.(\d+)")
_COMPARATOR = re.compile(r"^(>=|<=|==|!=|>|<)\s*(\d+(?:\.\d+){0,2})$")


class ProjectError(Exception):
    """valtrion.json is unreadable or invalid, or the named Unity project does not exist."""


# -- valtrion.json ----------------------------------------------------------------------------------------------------------


def find_project_file(start: Path) -> Path | None:
    """The nearest `tools/valtrion/valtrion.json` in `start` or a parent folder; the search ends at the first folder with a `.git`."""
    start = start.resolve()
    for folder in (start, *start.parents):
        candidate = folder / PROJECT_FOLDER / PROJECT_FILE
        if candidate.is_file():
            return candidate
        if (folder / ".git").exists():
            return None
    return None


def profiles_file(project: Path) -> Path:
    """The build profiles of a Unity project: `tools/valtrion/profiles.json` in the project folder or the nearest parent, up to the
    repository root (the first folder with a `.git`). When there is none, the path where it is expected (the file may not exist)."""
    project = project.resolve()
    root: Path | None = None
    for folder in (project, *project.parents):
        candidate = folder / PROJECT_FOLDER / PROFILES_FILE
        if candidate.is_file():
            return candidate
        if (folder / ".git").exists():
            root = folder
            break
    return (root or project) / PROJECT_FOLDER / PROFILES_FILE


def load_project_file(path: Path) -> Path:
    """The Unity project folder a `valtrion.json` names, checked to exist."""
    try:
        document = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as error:
        raise ProjectError(f"cannot read {path}: {error}") from error
    unity = document.get("unityProject") if isinstance(document, dict) else None
    if not isinstance(unity, str) or not unity:
        raise ProjectError(f'{path} must be an object with "unityProject": "<path relative to this file>"')
    if "checks" in document:
        raise ProjectError(f'{path}: "checks" names a check map; Valtrion 1.0 selects nothing and no longer reads checks.json. '
                           'Remove the "checks" key (and the map file). See the Core CHANGELOG, 1.0.0.')
    unknown = sorted(key for key in document if key != "unityProject")
    if unknown:
        raise ProjectError(f'{path}: unknown key {", ".join(repr(key) for key in unknown)}; the only key is "unityProject"')
    project = (path.parent / unity).resolve()
    if not project.is_dir():
        raise ProjectError(f"{path}: unityProject {unity!r} is not a folder ({project})")
    return project


def leftover_check_map(folder: Path) -> Path | None:
    """`validation/device/checks.json` (the old default place of the check map) in `folder` or a parent up to the project or repository root, or None.

    The search ends at the first folder that holds `tools/valtrion/valtrion.json` or `.git`. Without either, only `folder` itself is searched.
    """
    folder = folder.resolve()
    levels = (folder, *folder.parents)
    chain = [folder]
    for index, candidate in enumerate(levels):
        if (candidate / PROJECT_FOLDER / PROJECT_FILE).exists() or (candidate / ".git").exists():
            chain = list(levels[: index + 1])
            break
    for candidate in chain:
        found = candidate / "validation" / "device" / "checks.json"
        if found.is_file():
            return found
    return None


def resolve_unity_project(explicit: Path | None = None, environ: Mapping[str, str] | None = None, cwd: Path | None = None) -> Path | None:
    """`--project-dir`, else `GDV_UNITY_PROJECT`, else the project named by the nearest tools/valtrion/valtrion.json; None when none is set."""
    if explicit is not None:
        return explicit.resolve()
    environment = os.environ if environ is None else environ
    if environment.get(PROJECT_ENV):
        return Path(environment[PROJECT_ENV]).expanduser().resolve()
    found = find_project_file(cwd or Path.cwd())
    return load_project_file(found) if found else None


# -- compat.json ------------------------------------------------------------------------------------------------------------


def compat_file() -> Path | None:
    """The compatibility table: the copy packed into the wheel or, in a checkout, `compat.json` at the repository root."""
    here = Path(__file__).resolve().parent
    for candidate in (here / "_compat.json", here.parent.parent / "compat.json"):
        if candidate.is_file():
            return candidate
    return None


def parse_version(text: str) -> tuple[int, int, int]:
    parts = [int(part) for part in re.findall(r"\d+", text.split("-", 1)[0].split("+", 1)[0])[:3]]
    return tuple(parts + [0] * (3 - len(parts)))  # type: ignore[return-value]


def version_in_range(version: str, spec: str) -> bool:
    """`spec` is comma-separated comparators such as `>=0.7.0,<0.8`."""
    number = parse_version(version)
    for part in spec.split(","):
        match = _COMPARATOR.match(part.strip())
        if match is None:
            raise ProjectError(f"unsupported core range {spec!r}")
        operator, bound = match.group(1), parse_version(match.group(2))
        if not {">=": number >= bound, "<=": number <= bound, "==": number == bound, "!=": number != bound,
                ">": number > bound, "<": number < bound}[operator]:
            return False
    return True


def package_matches(version: str, pattern: str) -> bool:
    """`0.7.x` matches 0.7.0 and 0.7.12; a segment without `x` must be equal."""
    wanted = pattern.split(".")
    have = [str(part) for part in parse_version(version)]
    return all(w == "x" or w == h for w, h in zip(wanted, have)) and len(wanted) <= 3


def load_compat(path: Path | None = None) -> list[dict]:
    return load_compat_document(path)[1]


def load_compat_document(path: Path | None = None) -> tuple[str, list[dict]]:
    """(Unity package id, ranges) of compat.json; the id is stored there, so it lives in one place."""
    path = path or compat_file()
    if path is None:
        raise ProjectError("compat.json is missing from this installation")
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise ProjectError(f"cannot read {path}: {error}") from error
    ranges = document.get("ranges") if isinstance(document, dict) else None
    if not isinstance(ranges, list) or not all(isinstance(r, dict) and "package" in r and "core" in r for r in ranges):
        raise ProjectError(f"{path} must hold a list of ranges with package and core")
    package = document.get("package")
    if not isinstance(package, str) or not package:
        raise ProjectError(f"{path} must name the Unity package in \"package\"")
    return package, ranges


# -- the package in a Unity project -----------------------------------------------------------------------------------------


def _read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8-sig"))


def package_version(project: Path, package: str = UNITY_PACKAGE) -> tuple[str, str]:
    """(state, text): `absent` with the reason, `found` with the version, or `unknown` with the reason."""
    lock_path = project / "Packages" / "packages-lock.json"
    if not lock_path.is_file():
        return "absent", f"{lock_path} does not exist"
    try:
        lock = _read_json(lock_path)
    except (OSError, ValueError) as error:
        return "unknown", f"{lock_path} cannot be read: {error}"
    dependencies = lock.get("dependencies") if isinstance(lock, dict) else None
    entry = dependencies.get(package) if isinstance(dependencies, dict) else None
    if entry is None:
        return "absent", f"{package} is not in {lock_path}"
    if not isinstance(entry, dict):
        return "unknown", f"the lock entry of {package} is not an object"
    version = str(entry.get("version", ""))
    if _SEMVER.match(version):
        return "found", version
    if version.startswith("file:"):
        manifest = (project / "Packages" / version[len("file:"):] / "package.json").resolve()
    elif entry.get("source") == "embedded":
        manifest = project / "Packages" / package / "package.json"
    else:  # a git package: Unity unpacks it to Library/PackageCache/<name>@<hash prefix>
        cache = project / "Library" / "PackageCache"
        revision = str(entry.get("hash", ""))
        folders = sorted(path for path in cache.glob(f"{package}@*") if path.is_dir()) if cache.is_dir() else []
        named = [path for path in folders if revision.startswith(path.name.split("@", 1)[1])]
        chosen = named or folders
        if len(chosen) != 1:
            return "unknown", (f"the version of {UNITY_PACKAGE} cannot be read from the package cache "
                               "(Unity has not resolved the packages of this project yet)")
        manifest = chosen[0] / "package.json"
    try:
        found = str(_read_json(manifest).get("version", ""))
    except (OSError, ValueError, AttributeError):
        return "unknown", f"cannot read the version from {manifest}"
    return ("found", found) if _SEMVER.match(found) else ("unknown", f"{manifest} has no usable version")


def check_project(project: Path, core_version: str = __version__, compat_path: Path | None = None) -> dict:
    """`{"status": "ok"|"skipped"|"BLOCKED", "reason": ..., "action": ...}`; skipped when the project does not use the Unity package."""
    try:
        package, ranges = load_compat_document(compat_path)
    except ProjectError as error:
        return {"status": "BLOCKED", "reason": str(error), "action": "reinstall valtrion"}
    state, text = package_version(project, package)
    if state == "absent":
        return {"status": "skipped", "reason": text}
    if state == "unknown":
        return {"status": "BLOCKED", "reason": text, "action": "let Unity resolve the packages, then retry: "
                f"`valtrion unity run --no-offload --project-dir \"{project}\" -- -batchmode -quit -logFile <log>`, or open the project in Unity"}
    matching = [r for r in ranges if package_matches(text, str(r["package"]))]
    if not matching:
        return {"status": "BLOCKED", "package": text, "core": core_version,
                "reason": f"{package} {text} is not in compat.json",
                "action": f"update {package} to a listed version ({', '.join(str(r['package']) for r in ranges)}) or install a core that lists {text}"}
    try:
        supported = any(version_in_range(core_version, str(r["core"])) for r in matching)
    except ProjectError as error:
        return {"status": "BLOCKED", "reason": str(error), "action": "reinstall valtrion"}
    if supported:
        return {"status": "ok", "package": text, "core": core_version, "reason": f"{package} {text} supports core {core_version}"}
    wanted = " or ".join(str(r["core"]) for r in matching)
    return {"status": "BLOCKED", "package": text, "core": core_version,
            "reason": f"{package} {text} needs core {wanted}, but this is core {core_version}",
            "action": f"install a core in that range (`valtrion hosts sync` after installing it here) or move the package to a version that supports {core_version}"}


# -- Valtrion files outside tools/valtrion/ ---------------------------------------------------------------------------------

#: Folders the search for stray files never enters (VCS data, Unity and package caches, build output).
_SKIPPED_FOLDERS = frozenset({".git", "Library", "node_modules", "Temp", "Builds", "Logs", "obj", "PackageCache", "UserSettings"})
MAX_STRAY_WARNINGS = 20
_MAX_VISITED = 200_000
_PROFILES_SCHEMA = b"gdv.profiles/1"


def repository_root(folder: Path) -> Path | None:
    """The nearest folder, `folder` included, that has a `.git` (a folder, or a file in a worktree or submodule)."""
    folder = folder.resolve()
    for candidate in (folder, *folder.parents):
        if (candidate / ".git").exists():
            return candidate
    return None


def _is_profiles_document(path: Path) -> bool:
    try:
        with open(path, "rb") as handle:
            return _PROFILES_SCHEMA in handle.read(1_000_000)
    except OSError:
        return False


def stray_files(project: Path) -> list[str]:
    """Warnings for Valtrion files outside `tools/valtrion/`: `valtrion.json`, a `gdv.profiles/1` `profiles.json`, `checks.json` and
    `*.plan.json` / `*.pipeline.json` files, and a `validation/device/` folder. The walk covers the repository of the Unity project
    (without a `.git`, the Unity project folder), skips `_SKIPPED_FOLDERS` and `tools/valtrion/`, and visits folders in sorted order.
    At most `MAX_STRAY_WARNINGS` are listed, then a count of the rest."""
    project = project.resolve()
    root = repository_root(project) or project
    right_place = root / PROJECT_FOLDER
    found: list[str] = []
    visited = 0
    for current, folders, files in os.walk(root):
        here = Path(current)
        folders[:] = sorted(name for name in folders if name not in _SKIPPED_FOLDERS and here / name != right_place)
        relative = here.relative_to(root).as_posix()
        if here.name == "device" and here.parent.name == "validation" and any(name != "checks.json" for name in files):
            found.append(f"{relative}/ is a Valtrion folder in the wrong place: move plans and baselines to tools/valtrion/plans/ and tools/valtrion/baselines/")
        for name in sorted(files):
            visited += 1
            path = here / name
            shown = name if relative == "." else f"{relative}/{name}"
            if name == PROJECT_FILE:
                found.append(f"{shown} is not read: move it to tools/valtrion/{PROJECT_FILE} (unityProject relative to the new place)")
            elif name == PROFILES_FILE and _is_profiles_document(path):
                found.append(f"{shown} is not read: move it to tools/valtrion/{PROFILES_FILE}")
            elif name == "checks.json" and here.name == "device" and here.parent.name == "validation":
                found.append(f"{shown} is a check map: Valtrion 1.0 selects nothing and no longer reads it; delete it (see the Core CHANGELOG, 1.0.0)")
            elif name.endswith((".plan.json", ".pipeline.json")):
                found.append(f"{shown} is outside tools/valtrion/: move it to tools/valtrion/plans/{name}")
        if visited > _MAX_VISITED:
            break
    if len(found) > MAX_STRAY_WARNINGS:
        found = found[:MAX_STRAY_WARNINGS] + [f"{len(found) - MAX_STRAY_WARNINGS} more Valtrion files outside tools/valtrion/"]
    return found
