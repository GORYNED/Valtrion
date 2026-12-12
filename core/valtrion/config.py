"""Machine-local configuration under the valtrion home: host inventory, host settings and the device registry.

`hosts.json` (`gdv.hosts/1`) lists where work may run; the local machine is added automatically when it is not listed.
`host.json` holds this machine's own settings (artifacts root, retention). `registry.json` (`gdv.registry/1`) holds the devices
discovered on this host; discovery refreshes it, aliases, classes, capabilities and notes are edited by hand and survive a refresh.
A device a refresh does not find stays registered as offline (`online: false`) until `valtrion devices --forget` removes it.
"""

from __future__ import annotations

import math
import os
import re
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Sequence

from . import buildcache, constants, core, devicecache, resultcache, workroot
from .adapter import DeviceInfo
from .resolver import HostInfo
from .schema import Validator, validate_document

DEFAULT_RETENTION_DAYS = 30
#: `scratch.maxAgeHours`: how long a scratch copy lives (its marker's expiry) when it names no time of its own, and how long an
#: expired one must be idle before the sweep removes it.
DEFAULT_SCRATCH_MAX_AGE_HOURS = 24.0


class ConfigError(Exception):
    """A configuration file is unreadable or violates its contract."""


@dataclass(frozen=True)
class HostEntry:
    id: str
    kind: str  # local or ssh
    os: str
    artifacts_root: Path
    ssh_target: str | None = None
    connect_timeout_sec: int = 10
    roles: tuple[str, ...] = ()
    projects_root: str | None = None
    worktree_policy: str | None = None
    declared: dict = field(default_factory=dict)
    auto: bool = False  # synthesized, not read from hosts.json
    valtrion_command: str | None = None  # absolute path of the valtrion command on an SSH host
    python: str | None = None  # absolute path of the Python (3.10+) hosts sync uses on an SSH host
    artifacts_root_text: str | None = None  # artifactsRoot exactly as written; a remote POSIX path must not be shown through this machine's Path
    offload: bool = False  # this machine may send Unity Editor runs to this host while its own slots are busy

    def info(self) -> HostInfo:
        return HostInfo(self.id, self.kind, self.os, self.ssh_target, self.connect_timeout_sec)


@dataclass(frozen=True)
class ManagedCheckout:
    id: str
    path: Path  # the root of the git checkout


@dataclass(frozen=True)
class ManagedProject:
    """`host.json` `projects.<name>`: a small pool of build checkouts valtrion owns, and the remote it can create them from."""
    name: str
    checkouts: tuple[ManagedCheckout, ...]
    remote: str | None = None
    unity_path: str = "."  # the Unity project below the checkout root
    default: str = ""  # id of the checkout used when a job names none

    def pick(self, checkout_id: str | None) -> ManagedCheckout | None:
        wanted = checkout_id or self.default or self.checkouts[0].id
        return next((item for item in self.checkouts if item.id == wanted), None)

    def project_dir(self, item: ManagedCheckout) -> Path:
        return item.path if self.unity_path in ("", ".") else item.path / self.unity_path


@dataclass(frozen=True)
class UnityAccelerator:
    """`host.json` `unityAccelerator`: a Unity Accelerator (cache server) for imported assets, given to Unity on the command line."""
    endpoint: str  # host:port
    namespace_prefix: str | None = None
    download: bool = True
    upload: bool = True

    def unity_args(self) -> list[str]:
        """The switches of a Unity batch-mode command line; batch mode does not reliably take them from the Editor preferences."""
        argv = ["-EnableCacheServer", "-cacheServerEndpoint", self.endpoint]
        if self.namespace_prefix:
            argv += ["-cacheServerNamespacePrefix", self.namespace_prefix]
        return argv + ["-cacheServerEnableDownload", "true" if self.download else "false",
                       "-cacheServerEnableUpload", "true" if self.upload else "false"]


_ENDPOINT = re.compile(r"(?:[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?|\[[0-9A-Fa-f:.]+\]):([0-9]{1,5})")
_NAMESPACE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")


def _load_unity_accelerator(value: Any) -> UnityAccelerator | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ConfigError("host.json: unityAccelerator must be an object")
    unknown = sorted(set(value) - {"endpoint", "namespacePrefix", "download", "upload"})
    if unknown:
        raise ConfigError(f"host.json: unityAccelerator has unknown keys: {', '.join(unknown)}")
    endpoint = value.get("endpoint")
    match = _ENDPOINT.fullmatch(endpoint) if isinstance(endpoint, str) else None
    if match is None or not 1 <= int(match.group(1)) <= 65535:
        raise ConfigError("host.json: unityAccelerator.endpoint must be host:port (for example 127.0.0.1:10080)")
    prefix = value.get("namespacePrefix")
    if prefix is not None and (not isinstance(prefix, str) or not _NAMESPACE.fullmatch(prefix)):
        raise ConfigError("host.json: unityAccelerator.namespacePrefix must be 1-64 letters, digits, '.', '_' or '-'")
    for key in ("download", "upload"):
        if not isinstance(value.get(key, True), bool):
            raise ConfigError(f"host.json: unityAccelerator.{key} must be true or false")
    return UnityAccelerator(endpoint, prefix, value.get("download", True), value.get("upload", True))


def unity_accelerator_args(home: Path | None = None) -> list[str]:
    """The cache-server switches for a Unity batch build on this host (empty when `host.json` names no `unityAccelerator`)."""
    accelerator = load_host_settings(home).unity_accelerator
    return accelerator.unity_args() if accelerator is not None else []


@dataclass(frozen=True)
class HostSettings:
    artifacts_root: Path
    retention_days: float = DEFAULT_RETENTION_DAYS
    work_root: Path = field(default_factory=workroot.default_work_root)
    #: `disk.minFreeGiB`: free space the work root's volume must have before a build; None (the default) turns the check off.
    min_free_gib: float | None = None
    #: `disk.keepDaysUnderPressure`: run folders older than this are removed when space is low (instead of `retention.keepDays`).
    keep_days_under_pressure: float = 2.0
    #: `projects`: the projects whose build checkouts valtrion owns (see `checkout.py`).
    projects: tuple["ManagedProject", ...] = ()
    #: `disk.waitSec`: how long a build waits for free space before it is BLOCKED (0, the default, blocks at once). `--disk-wait` wins.
    disk_wait_sec: float = 0.0
    #: Where the staged CLI copies of background jobs live (`<valtrion home>/tools`); None keeps them in the work root.
    tools_root: Path | None = None
    #: `unityAccelerator`: the cache server every Unity batch build of the platform adapters uses; None (the default) uses none.
    unity_accelerator: "UnityAccelerator | None" = None
    #: `buildCache`: retention of the published builds (`maxEntries`, `keepDays`, `dirtyKeepDays`); the built-in limits by default.
    build_cache: buildcache.Retention = field(default_factory=buildcache.Retention)
    #: `resultCache`: whether pipelines reuse cached passing results without `--reuse-results` (off), and their retention.
    result_cache: resultcache.Settings = field(default_factory=resultcache.Settings)
    #: `repeatGuard.windowSec`: an identical pipeline start within this many seconds is refused (0, the default, turns it off).
    repeat_guard_sec: float = 0.0
    #: `scratch.maxAgeHours`: the default lifetime of a scratch copy and the idle time before the sweep removes an expired one.
    scratch_max_age_hours: float = DEFAULT_SCRATCH_MAX_AGE_HOURS
    #: `disk.deviceInstallCacheKeep`: how many copies of each installed app valtrion leaves in the device service's cache on a Mac
    #: (`devicecache.py`); None (`null`) leaves that cache alone.
    device_install_cache_keep: int | None = devicecache.DEFAULT_KEEP
    #: `retention.maxGiB`: run folders beyond this total size are removed, oldest first, by `gc` and when space is low; None: no limit.
    retention_max_gib: float | None = None
    #: `retention.deviceOutputOnPass`: `keep` (the default) or `drop`: with `drop` the output pulled from the device is removed when the
    #: run passes (a failed run keeps it as evidence); the result and the logs stay.
    keep_device_output_on_pass: bool = True

    def project(self, name: str) -> "ManagedProject | None":
        return next((item for item in self.projects if item.name == name), None)

    @property
    def roots(self) -> workroot.WorkRoots:
        return workroot.WorkRoots(self.work_root, self.tools_root)


def hosts_path(home: Path | None = None) -> Path:
    return (home or core.valtrion_home()) / "hosts.json"


def host_json_path(home: Path | None = None) -> Path:
    return (home or core.valtrion_home()) / "host.json"


def registry_path(home: Path | None = None) -> Path:
    return (home or core.valtrion_home()) / "registry.json"


def _read_document(path: Path, validator: Validator | None) -> Any | None:
    try:
        document = core.read_json(path)
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as error:
        raise ConfigError(f"cannot read {path}: {error}") from error
    schema_id, errors = validate_document(document, validator)
    if errors:
        raise ConfigError(f"{path} is not a valid {schema_id}: " + "; ".join(errors))
    return document


def load_host_settings(home: Path | None = None) -> HostSettings:
    """Host settings from host.json; `GDV_WORK_ROOT` overrides the work root for this process (it must be absolute)."""
    settings = _load_host_settings(home)
    override = os.environ.get(workroot.WORK_ROOT_ENV)
    if not override:
        return settings
    path = Path(override).expanduser()
    if not path.is_absolute():
        raise ConfigError(f"{workroot.WORK_ROOT_ENV} must be an absolute path (or start with ~)")
    return replace(settings, work_root=path)


def _load_host_settings(home: Path | None = None) -> HostSettings:
    home = home or core.valtrion_home()
    default_root = home / "artifacts"
    default_work = _default_work_root(home)
    try:
        document = core.read_json(host_json_path(home))
    except FileNotFoundError:
        return HostSettings(default_root, work_root=default_work, tools_root=home / "tools")
    except (OSError, ValueError) as error:
        raise ConfigError(f"cannot read {host_json_path(home)}: {error}") from error
    if not isinstance(document, dict):
        raise ConfigError(f"{host_json_path(home)} must be an object")
    root = document.get("artifactsRoot")
    if root is not None and (not isinstance(root, str) or not root):
        raise ConfigError("host.json: artifactsRoot must be a non-empty string")
    work = document.get("workRoot")
    if work is not None and (not isinstance(work, str) or not work):
        raise ConfigError("host.json: workRoot must be a non-empty string")
    if work is not None and not Path(work).expanduser().is_absolute():
        raise ConfigError("host.json: workRoot must be an absolute path (or start with ~)")
    retention = document.get("retention", {})
    days = retention.get("keepDays", DEFAULT_RETENTION_DAYS) if isinstance(retention, dict) else DEFAULT_RETENTION_DAYS
    if isinstance(days, bool) or not isinstance(days, (int, float)) or days < 0:
        raise ConfigError("host.json: retention.keepDays must be a non-negative number")
    max_gib = retention.get("maxGiB") if isinstance(retention, dict) else None
    if max_gib is not None and (isinstance(max_gib, bool) or not isinstance(max_gib, (int, float)) or not math.isfinite(max_gib) or max_gib <= 0):
        raise ConfigError("host.json: retention.maxGiB must be a positive number")
    on_pass = retention.get("deviceOutputOnPass", "keep") if isinstance(retention, dict) else "keep"
    if on_pass not in ("keep", "drop"):
        raise ConfigError('host.json: retention.deviceOutputOnPass must be "keep" or "drop"')
    disk = document.get("disk", {})
    if not isinstance(disk, dict):
        raise ConfigError("host.json: disk must be an object")
    minimum = disk.get("minFreeGiB")
    if minimum is not None and (isinstance(minimum, bool) or not isinstance(minimum, (int, float)) or not math.isfinite(minimum) or minimum <= 0):
        raise ConfigError("host.json: disk.minFreeGiB must be a positive number")
    pressure_days = disk.get("keepDaysUnderPressure", 2.0)
    if isinstance(pressure_days, bool) or not isinstance(pressure_days, (int, float)) or not math.isfinite(pressure_days) or pressure_days < 0:
        raise ConfigError("host.json: disk.keepDaysUnderPressure must be a non-negative number")
    wait_sec = disk.get("waitSec", 0)
    if isinstance(wait_sec, bool) or not isinstance(wait_sec, (int, float)) or not math.isfinite(wait_sec) or wait_sec < 0:
        raise ConfigError("host.json: disk.waitSec must be a non-negative number")
    cache_keep = disk.get("deviceInstallCacheKeep", devicecache.DEFAULT_KEEP)
    if cache_keep is not None and (isinstance(cache_keep, bool) or not isinstance(cache_keep, int) or cache_keep < 0):
        raise ConfigError("host.json: disk.deviceInstallCacheKeep must be a non-negative integer or null")
    projects = _load_projects(document.get("projects", {}), home)
    return HostSettings(Path(root).expanduser() if root else default_root, float(days),
                        Path(work).expanduser() if work else default_work, float(minimum) if minimum is not None else None,
                        float(pressure_days), projects, float(wait_sec), tools_root=home / "tools",
                        unity_accelerator=_load_unity_accelerator(document.get("unityAccelerator")),
                        build_cache=_load_build_cache(document.get("buildCache")),
                        result_cache=_load_result_cache(document.get("resultCache")),
                        repeat_guard_sec=_load_repeat_guard(document.get("repeatGuard")),
                        scratch_max_age_hours=_load_scratch(document.get("scratch")),
                        device_install_cache_keep=cache_keep,
                        retention_max_gib=float(max_gib) if max_gib is not None else None,
                        keep_device_output_on_pass=on_pass == "keep")


def _load_result_cache(value: Any) -> resultcache.Settings:
    if value is None:
        return resultcache.Settings()
    if not isinstance(value, dict):
        raise ConfigError("host.json: resultCache must be an object")
    unknown = sorted(set(value) - {"reuse", "keepDays", "maxEntries"})
    if unknown:
        raise ConfigError(f"host.json: resultCache has unknown keys: {', '.join(unknown)}")
    reuse = value.get("reuse", False)
    if not isinstance(reuse, bool):
        raise ConfigError("host.json: resultCache.reuse must be true or false")
    days = value.get("keepDays", resultcache.DEFAULT_KEEP_DAYS)
    if isinstance(days, bool) or not isinstance(days, (int, float)) or not math.isfinite(days) or days < 0:
        raise ConfigError("host.json: resultCache.keepDays must be a non-negative number")
    entries = value.get("maxEntries", resultcache.DEFAULT_MAX_ENTRIES)
    if isinstance(entries, bool) or not isinstance(entries, int) or entries < 0:
        raise ConfigError("host.json: resultCache.maxEntries must be a non-negative integer")
    return resultcache.Settings(reuse, float(days), entries)


def _load_repeat_guard(value: Any) -> float:
    if value is None:
        return 0.0
    if not isinstance(value, dict):
        raise ConfigError("host.json: repeatGuard must be an object")
    unknown = sorted(set(value) - {"windowSec"})
    if unknown:
        raise ConfigError(f"host.json: repeatGuard has unknown keys: {', '.join(unknown)}")
    window = value.get("windowSec", 0)
    if isinstance(window, bool) or not isinstance(window, (int, float)) or not math.isfinite(window) or window < 0:
        raise ConfigError("host.json: repeatGuard.windowSec must be a non-negative number")
    return float(window)


def _load_scratch(value: Any) -> float:
    if value is None:
        return DEFAULT_SCRATCH_MAX_AGE_HOURS
    if not isinstance(value, dict):
        raise ConfigError("host.json: scratch must be an object")
    unknown = sorted(set(value) - {"maxAgeHours"})
    if unknown:
        raise ConfigError(f"host.json: scratch has unknown keys: {', '.join(unknown)}")
    hours = value.get("maxAgeHours", DEFAULT_SCRATCH_MAX_AGE_HOURS)
    if isinstance(hours, bool) or not isinstance(hours, (int, float)) or not math.isfinite(hours) or hours <= 0:
        raise ConfigError("host.json: scratch.maxAgeHours must be a positive number")
    return float(hours)


def _load_build_cache(value: Any) -> buildcache.Retention:
    if value is None:
        return buildcache.Retention()
    if not isinstance(value, dict):
        raise ConfigError("host.json: buildCache must be an object")
    unknown = sorted(set(value) - {"maxEntries", "keepDays", "dirtyKeepDays", "perSource"})
    if unknown:
        raise ConfigError(f"host.json: buildCache has unknown keys: {', '.join(unknown)}")
    entries = value.get("maxEntries", buildcache.DEFAULT_MAX_ENTRIES)
    if isinstance(entries, bool) or not isinstance(entries, int) or entries < 0:
        raise ConfigError("host.json: buildCache.maxEntries must be a non-negative integer")
    days = {}
    for key, default in (("keepDays", buildcache.DEFAULT_KEEP_DAYS), ("dirtyKeepDays", buildcache.DEFAULT_DIRTY_KEEP_DAYS)):
        number = value.get(key, default)
        if isinstance(number, bool) or not isinstance(number, (int, float)) or not math.isfinite(number) or number < 0:
            raise ConfigError(f"host.json: buildCache.{key} must be a non-negative number")
        days[key] = float(number)
    per_source = value.get("perSource")
    if per_source is not None and (isinstance(per_source, bool) or not isinstance(per_source, int) or per_source < 1):
        raise ConfigError("host.json: buildCache.perSource must be a positive integer")
    return buildcache.Retention(entries, days["keepDays"], days["dirtyKeepDays"], per_source)


#: The kinds of work that can be offloaded: a pipeline on the Editor platform (EditMode and PlayMode tests) and `unity run`.
OFFLOAD_KINDS = ("editor", "unity-run")


@dataclass(frozen=True)
class OffloadSettings:
    """`host.json` `offload`. As the host that receives work: `accept` and `kinds`, `maxBundleMiB`. As the host that sends it: `settleSec` (how
    long a job that finds every Editor slot busy looks for a free host before it joins the local queue), `lostSec` (how long a host
    that does not answer is waited for after the remote run started), `rerunLocal` (run again here once when it is lost) and `startSec` (how
    long a `unity run` sent to a host waits for Unity to start there before it runs here instead; 0: no limit)."""
    accept: bool = False
    kinds: tuple[str, ...] = OFFLOAD_KINDS
    max_bundle_mib: int = 512
    settle_sec: float = 30.0
    lost_sec: float = 120.0
    rerun_local: bool = True
    start_sec: float = 300.0


def load_offload_settings(home: Path | None = None) -> OffloadSettings:
    base = home or core.valtrion_home()
    try:
        document = core.read_json(host_json_path(base))
    except FileNotFoundError:
        return OffloadSettings()
    except (OSError, ValueError) as error:
        raise ConfigError(f"cannot read {host_json_path(base)}: {error}") from error
    value = document.get("offload") if isinstance(document, dict) else None
    if value is None:
        return OffloadSettings()
    if not isinstance(value, dict):
        raise ConfigError("host.json: offload must be an object")
    unknown = sorted(set(value) - {"accept", "kinds", "maxBundleMiB", "settleSec", "lostSec", "rerunLocal", "startSec"})
    if unknown:
        raise ConfigError(f"host.json: offload has unknown keys: {', '.join(unknown)}")
    for key in ("accept", "rerunLocal"):
        if not isinstance(value.get(key, True), bool):
            raise ConfigError(f"host.json: offload.{key} must be true or false")
    kinds = value.get("kinds", list(OFFLOAD_KINDS))
    if not isinstance(kinds, list) or not kinds or any(kind not in OFFLOAD_KINDS for kind in kinds):
        raise ConfigError(f"host.json: offload.kinds must be a non-empty list of: {', '.join(OFFLOAD_KINDS)}")
    size = value.get("maxBundleMiB", 512)
    if isinstance(size, bool) or not isinstance(size, int) or size < 1:
        raise ConfigError("host.json: offload.maxBundleMiB must be a positive integer")
    seconds = {}
    for key, default in (("settleSec", 30.0), ("lostSec", 120.0), ("startSec", 300.0)):
        number = value.get(key, default)
        if isinstance(number, bool) or not isinstance(number, (int, float)) or not math.isfinite(number) or number < 0:
            raise ConfigError(f"host.json: offload.{key} must be a non-negative number")
        seconds[key] = float(number)
    return OffloadSettings(bool(value.get("accept", False)), tuple(dict.fromkeys(kinds)), size, seconds["settleSec"], seconds["lostSec"],
                           bool(value.get("rerunLocal", True)), seconds["startSec"])


def default_lease_wait(home: Path | None = None) -> float | None:
    """`leaseWaitSec` of host.json: how long a run, build or job waits for a leased device or Editor slot when its caller names no wait
    (`--lease-wait`, a profile's `leaseWaitSec`). None when host.json does not set it (builds then do not wait, `unity run` waits 1800 s)."""
    base = home or core.valtrion_home()
    try:
        document = core.read_json(host_json_path(base))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as error:
        raise ConfigError(f"cannot read {host_json_path(base)}: {error}") from error
    value = document.get("leaseWaitSec") if isinstance(document, dict) else None
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
        raise ConfigError("host.json: leaseWaitSec must be a non-negative number")
    return float(value)


def lfs_materialize(home: Path | None = None) -> bool:
    """`lfs.materialize` of host.json: whether `unity run` turns Git LFS pointer files of the project into their content before Unity
    starts (see `lfs.py`). True when host.json does not set it."""
    base = home or core.valtrion_home()
    try:
        document = core.read_json(host_json_path(base))
    except FileNotFoundError:
        return True
    except (OSError, ValueError) as error:
        raise ConfigError(f"cannot read {host_json_path(base)}: {error}") from error
    value = document.get("lfs") if isinstance(document, dict) else None
    if value is None:
        return True
    if not isinstance(value, dict):
        raise ConfigError("host.json: lfs must be an object")
    unknown = sorted(set(value) - {"materialize"})
    if unknown:
        raise ConfigError(f"host.json: lfs has unknown keys: {', '.join(unknown)}")
    materialize = value.get("materialize", True)
    if not isinstance(materialize, bool):
        raise ConfigError("host.json: lfs.materialize must be true or false")
    return materialize


def _host_flag(key: str, default: bool, home: Path | None) -> bool:
    base = home or core.valtrion_home()
    try:
        document = core.read_json(host_json_path(base))
    except FileNotFoundError:
        return default
    except (OSError, ValueError) as error:
        raise ConfigError(f"cannot read {host_json_path(base)}: {error}") from error
    value = document.get(key) if isinstance(document, dict) else None
    if value is None:
        return default
    if not isinstance(value, bool):
        raise ConfigError(f"host.json: {key} must be true or false")
    return value


_BUILD_TARGET = re.compile(r"[A-Za-z][A-Za-z0-9]{0,63}")


def unity_build_target(home: Path | None = None) -> str | None:
    """`unityBuildTarget` of host.json: the `-buildTarget` that `unity run` passes to Unity when the command names none (for example
    `StandaloneWindows64` on a Windows host, `iOS` on a Mac), so one command line serves every host and the result cache knows the platform.
    None when host.json does not set it: the command is passed as it is."""
    base = home or core.valtrion_home()
    try:
        document = core.read_json(host_json_path(base))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as error:
        raise ConfigError(f"cannot read {host_json_path(base)}: {error}") from error
    value = document.get("unityBuildTarget") if isinstance(document, dict) else None
    if value is None:
        return None
    if not isinstance(value, str) or not _BUILD_TARGET.fullmatch(value):
        raise ConfigError("host.json: unityBuildTarget must be a Unity build target name such as StandaloneWindows64 or iOS")
    return value


def hidden_desktop(home: Path | None = None, default: bool = False) -> bool:
    """`hiddenDesktop` of host.json: whether `unity run` keeps the windows that tests open off the user's screen and away from the keyboard
    and the mouse (Windows: Unity runs on a desktop of its own; macOS: the Editor hides its own windows). `default` when host.json does not
    set it (the command line of `unity run` passes True)."""
    return _host_flag("hiddenDesktop", default, home)


def interactive_session(home: Path | None = None) -> bool:
    """`interactiveSession` of host.json (default true): whether a `unity run` that starts in a session without a desktop (SSH, a service;
    Windows) is handed to the interactive session of the logged-in user, where the windows that tests open can be drawn (`usersession.py`)."""
    return _host_flag("interactiveSession", True, home)


def progress_window(home: Path | None = None, default: bool = False) -> bool:
    """`progressWindow` of host.json: whether `unity run` shows one small window with the progress of the run (Windows only). `default`
    when host.json does not set it (the command line of `unity run` passes True)."""
    return _host_flag("progressWindow", default, home)


def check_launch_timeout(value: Any, where: str) -> float:
    """A `launchTimeoutSec` value: a finite number from 1 to `constants.LAUNCH_TIMEOUT_MAX_SEC`. Larger values are refused, never clamped:
    a launch wait has a hard upper limit, and a typo must not turn into a silent shorter or longer wait."""
    maximum = constants.LAUNCH_TIMEOUT_MAX_SEC
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 1 or value > maximum:
        raise ConfigError(f"{where}: launchTimeoutSec must be a number from 1 to {maximum} seconds (got {value!r})")
    return float(value)


def default_launch_timeout(home: Path | None = None) -> float | None:
    """`launchTimeoutSec` of host.json: the launch wait of a run whose stage and command line name none. None when host.json does
    not set it (the default is `constants.LAUNCH_TIMEOUT_DEFAULT_SEC`)."""
    base = home or core.valtrion_home()
    try:
        document = core.read_json(host_json_path(base))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as error:
        raise ConfigError(f"cannot read {host_json_path(base)}: {error}") from error
    value = document.get("launchTimeoutSec") if isinstance(document, dict) else None
    return None if value is None else check_launch_timeout(value, "host.json")


def default_checkout_path(home: Path, project: str, checkout_id: str) -> Path:
    """Where a managed checkout lives when `host.json` names no `path`: in the valtrion home, beside the other working state (registry,
    leases, incremental build folders), outside folders macOS guards with permission prompts and outside purgeable caches."""
    return home / "checkouts" / core.safe_segment(project) / checkout_id


def _load_projects(value: Any, home: Path) -> tuple[ManagedProject, ...]:
    if not isinstance(value, dict):
        raise ConfigError("host.json: projects must be an object")
    found: list[ManagedProject] = []
    for name, item in value.items():
        where = f"host.json: projects.{name}"
        if not isinstance(item, dict) or not isinstance(item.get("checkouts"), list) or not item["checkouts"]:
            raise ConfigError(f"{where} must be an object with a non-empty checkouts list")
        checkouts: list[ManagedCheckout] = []
        for entry in item["checkouts"]:
            identifier = entry.get("id") if isinstance(entry, dict) else None
            path = entry.get("path") if isinstance(entry, dict) else None
            if not isinstance(identifier, str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,40}", identifier) or identifier == "auto":
                raise ConfigError(f"{where}.checkouts: every entry needs an id of letters, digits, '.', '_' and '-'")
            if path is not None and (not isinstance(path, str) or not path or not Path(path).expanduser().is_absolute()):
                raise ConfigError(f"{where}.checkouts[{identifier}].path must be an absolute path (or start with ~), or be left out")
            if any(existing.id == identifier for existing in checkouts):
                raise ConfigError(f"{where}.checkouts: the id {identifier} is used twice")
            checkouts.append(ManagedCheckout(identifier, Path(path).expanduser() if path else default_checkout_path(home, name, identifier)))
        remote = item.get("remote")
        if remote is not None and (not isinstance(remote, str) or not remote):
            raise ConfigError(f"{where}.remote must be a non-empty string")
        if remote is not None and (remote.startswith("-") or remote.lower().startswith("ext::")):
            raise ConfigError(f"{where}.remote must be a git URL or path, not an option or an ext:: transport")
        unity_path = item.get("unityPath", ".")
        if (not isinstance(unity_path, str) or Path(unity_path).is_absolute() or ".." in Path(unity_path).parts
                or Path(unity_path).drive or Path(unity_path).root or unity_path.startswith(("/", "\\"))):
            raise ConfigError(f"{where}.unityPath must be a relative path inside the checkout")
        default = item.get("default", checkouts[0].id)
        if default not in {c.id for c in checkouts}:
            raise ConfigError(f"{where}.default must be the id of one of its checkouts")
        found.append(ManagedProject(name, tuple(checkouts), remote, unity_path, default))
    seen: list[tuple[Path, str]] = []
    for project in found:
        for entry in project.checkouts:
            here = Path(os.path.normcase(os.path.abspath(entry.path.expanduser())))
            for other, label in seen:
                if here == other or other in here.parents or here in other.parents:
                    raise ConfigError(f"host.json: the checkout {project.name}/{entry.id} ({entry.path}) is the same folder as, or lies inside "
                                      f"or around, {label}; managed checkouts must not overlap")
            seen.append((here, f"{project.name}/{entry.id}"))
    return tuple(found)


def _default_work_root(home: Path) -> Path:
    """An explicit valtrion home (tests, scratch runs) keeps its work root inside it; the real home uses the platform default."""
    if home != core.valtrion_home():
        return home / "work"
    return workroot.default_work_root()


def local_entry(home: Path | None = None) -> HostEntry:
    settings = load_host_settings(home)
    return HostEntry(core.local_host_id(), "local", core.local_os(), settings.artifacts_root, auto=True)


def load_hosts(home: Path | None = None, validator: Validator | None = None) -> list[HostEntry]:
    """Configured hosts plus the local machine. A configured local entry wins; otherwise one is synthesized."""
    document = _read_document(hosts_path(home), validator)
    entries: list[HostEntry] = []
    for item in (document or {}).get("hosts", []):
        transport = item["transport"]
        entries.append(HostEntry(
            id=item["id"], kind=transport["kind"], os=item["os"], artifacts_root=Path(item["artifactsRoot"]), artifacts_root_text=item["artifactsRoot"],
            ssh_target=transport.get("sshTarget"), connect_timeout_sec=int(transport.get("connectTimeoutSec", 10)),
            roles=tuple(item.get("roles", ())), projects_root=item.get("projectsRoot"), worktree_policy=item.get("worktreePolicy"),
            declared=item.get("capabilities", {}), valtrion_command=item.get("valtrionCommand"), python=item.get("python"),
            offload=bool(item.get("offload", False))))
    if not any(entry.kind == "local" for entry in entries):
        entries.insert(0, local_entry(home))
    return entries


def find_host(host_id: str, home: Path | None = None) -> HostEntry:
    for entry in load_hosts(home):
        if entry.id == host_id:
            return entry
    raise ConfigError(f"host {host_id!r} is not configured (see `valtrion hosts`)")


def local_host(home: Path | None = None) -> HostEntry:
    return next(entry for entry in load_hosts(home) if entry.kind == "local")


def projects_root_problem(root: str, os_name: str) -> str | None:
    """Why `root` cannot be a projects root on a host of `os_name`: it must be absolute on the host (or `~/...` on a POSIX host),
    and not a path that the local shell rewrote on its way here (MSYS path conversion)."""
    from .remote import remote_path_problem
    rewritten = remote_path_problem(root, os_name)
    if rewritten:
        return rewritten.replace("the remote path", "the projects root").replace("set GDV_REMOTE_PROJECT or use a script", "pass it from a script")
    if os_name == "windows":
        ok = bool(re.match(r"^[A-Za-z]:[\\/]", root)) or root.startswith("\\\\")
    else:
        ok = root.startswith("/") or root == "~" or root.startswith("~/")
    return None if ok else f"the projects root {root!r} must be an absolute path on the host" + ("" if os_name == "windows" else " (or start with ~/)")


def add_ssh_host(
        host_id: str, ssh_target: str, os_name: str, artifacts_root: str, home: Path | None = None, projects_root: str | None = None,
        connect_timeout_sec: int | None = None, python: str | None = None, offload: bool = False) -> Path:
    """Add or replace an SSH host in hosts.json, keeping the other entries; the file is validated before it is written."""
    if projects_root:
        problem = projects_root_problem(projects_root, os_name)
        if problem:
            raise ConfigError(problem)
    path = hosts_path(home)
    document = _read_document(path, None) or {"schema": "gdv.hosts/1", "hosts": []}
    hosts = [item for item in document["hosts"] if item["id"] != host_id]
    transport: dict[str, Any] = {"kind": "ssh", "sshTarget": ssh_target}
    if connect_timeout_sec is not None:
        transport["connectTimeoutSec"] = connect_timeout_sec
    item: dict[str, Any] = {"id": host_id, "transport": transport, "os": os_name, "artifactsRoot": artifacts_root}
    if projects_root:
        item["projectsRoot"] = projects_root
    if python:
        item["python"] = python
    if offload:
        item["offload"] = True
    hosts.append(item)
    updated = {"schema": "gdv.hosts/1", "hosts": hosts}
    _, errors = validate_document(updated)
    if errors:
        raise ConfigError("the host would be invalid: " + "; ".join(errors))
    core.atomic_write_json(path, updated)
    return path


def set_host_command(host_id: str, command: str, python: str | None = None, *, home: Path | None = None) -> Path:
    """Record the absolute path of the valtrion command (and the Python that installed it) of an SSH host in hosts.json."""
    path = hosts_path(home)
    document = _read_document(path, None)
    hosts = (document or {}).get("hosts", [])
    for item in hosts:
        if item["id"] == host_id:
            item["valtrionCommand"] = command
            if python:
                item["python"] = python
            break
    else:
        raise ConfigError(f"host {host_id!r} is not in {path}")
    _, errors = validate_document(document)
    if errors:
        raise ConfigError("the host would be invalid: " + "; ".join(errors))
    core.atomic_write_json(path, document)
    return path


# -- registry ---------------------------------------------------------------------------------------------------------------


def load_registry(home: Path | None = None, validator: Validator | None = None) -> dict:
    document = _read_document(registry_path(home), validator)
    if document is not None:
        return document
    entry = local_entry(home)
    return {"schema": "gdv.registry/1", "host": {"id": entry.id, "os": entry.os, "roles": []}, "devices": []}


def merge_discovered(registry: dict, devices: Sequence[DeviceInfo], platforms: Sequence[str], host_id: str, seen_at: str | None = None) -> dict:
    """Refresh the devices of the given platforms from discovery, keeping alias, class override, capabilities and notes by id.
    A device of another platform stays untouched. A registered device that this discovery did not find is kept, marked
    `online: false` with what the owner set for it (an idle tunnel or a loose cable must not erase its class and capabilities);
    only `forget_device` removes it. Selection never uses a registry entry as an attached device: discovery decides that."""
    seen_at = seen_at or core.utc_now()
    previous = {item["id"]: item for item in registry.get("devices", [])}
    found = {device.id for device in devices}
    kept = [item for item in registry.get("devices", []) if item["platform"] not in platforms]
    kept += [{**item, "online": False} for item in registry.get("devices", []) if item["platform"] in platforms and item["id"] not in found]
    for device in devices:
        before = previous.get(device.id, {})
        item: dict[str, Any] = {
            "id": device.id, "hostId": host_id, "platform": device.platform, "class": before.get("class", device.device_class),
            "evidence": device.evidence, "capabilities": sorted(set(device.capabilities) | set(before.get("capabilities", []))),
            "exclusive": device.exclusive}
        if device.model:
            item["model"] = device.model
        if device.os_version:
            item["os"] = device.os_version
        for optional in ("alias", "notes"):
            if optional in before:
                item[optional] = before[optional]
        item["online"] = True
        item["lastSeen"] = seen_at
        kept.append(item)
    return {**registry, "devices": sorted(kept, key=lambda item: item["id"])}


def forget_device(registry: dict, device: str) -> tuple[dict, dict | None]:
    """The registry without the device named by id or alias, and the entry that was removed (None when no device has that name)."""
    devices = registry.get("devices", [])
    gone = next((item for item in devices if item["id"] == device), None) or next((item for item in devices if item.get("alias") == device), None)
    if gone is None:
        return registry, None
    return {**registry, "devices": [item for item in devices if item is not gone]}, gone


def is_online(item: dict) -> bool:
    return item.get("online", True) is not False


def save_registry(registry: dict, home: Path | None = None) -> Path:
    _, errors = validate_document(registry)
    if errors:
        raise ConfigError("the registry would be invalid: " + "; ".join(errors))
    path = registry_path(home)
    core.atomic_write_json(path, registry)
    return path


def registry_devices(registry: dict) -> list[DeviceInfo]:
    result = []
    for item in registry.get("devices", []):
        result.append(DeviceInfo(
            item["id"], item["platform"], item["class"], item.get("evidence", "physical"), item.get("model", ""),
            item.get("os", ""), tuple(item.get("capabilities", ())), item.get("exclusive", True)))
    return result
