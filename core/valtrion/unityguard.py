"""Checks before a Unity process starts: no Unity Editor runs outside a lease, and enough memory is free.

An Editor that a crashed run left behind, or one started by hand, holds a project open and memory without holding a lease, so a
leased run would collide with it or starve. The check reads the process list (`ps` on macOS and Linux, PowerShell and CIM on Windows) and
the free memory (`vm_stat`, `/proc/meminfo`, CIM) through a `Probe`, which the tests replace. A process is inside a lease when it or
one of its ancestors is the holder process of a live lease. An Editor outside every lease blocks a run only when it is a batch job
(`-runTests`, `-executeMethod`), holds the run's project, or its project cannot be read; an idle Editor of another project (one an agent
keeps open for screenshots) does not, and its memory still counts in the free-memory check. What cannot be read is reported as a note and
never blocks.

`host.json` setting `unityGuard`: `{"orphanEditors": true, "minFreeMemoryMiB": 2048}` (the values shown are the defaults;
`orphanEditors: false` and `minFreeMemoryMiB: 0` turn the checks off).
"""

from __future__ import annotations

import json
import math
import os
import re
import shutil
import subprocess
import time
import unicodedata
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable, Iterable, Sequence

from . import boundedrun, config, core, lease

DEFAULT_MIN_FREE_MEMORY_MIB = 2048.0
_COMMAND_LIMIT = 100


@dataclass(frozen=True)
class GuardSettings:
    orphan_editors: bool = True
    min_free_memory_mib: float = DEFAULT_MIN_FREE_MEMORY_MIB


OFF = GuardSettings(False, 0.0)


def load_settings(home: Path | None = None, default_on: bool = True) -> GuardSettings:
    """The `unityGuard` setting of host.json. Without it the checks are `default_on` (on for `unity run`; the build stage and the Editor
    provider pass False, so existing builds change only on a host that opts in with a `unityGuard` object)."""
    base = home or core.valtrion_home()
    absent = GuardSettings() if default_on else OFF
    try:
        document = core.read_json(base / "host.json")
    except FileNotFoundError:
        return absent
    except (OSError, ValueError) as error:
        raise config.ConfigError(f"cannot read {base / 'host.json'}: {error}") from error
    value = document.get("unityGuard") if isinstance(document, dict) else None
    if value is None:
        return absent
    if not isinstance(value, dict):
        raise config.ConfigError("host.json: unityGuard must be an object")
    unknown = sorted(set(value) - {"orphanEditors", "minFreeMemoryMiB"})
    if unknown:
        raise config.ConfigError(f"host.json: unityGuard has unknown keys: {', '.join(unknown)}")
    orphans = value.get("orphanEditors", True)
    if not isinstance(orphans, bool):
        raise config.ConfigError("host.json: unityGuard.orphanEditors must be true or false")
    memory = value.get("minFreeMemoryMiB", DEFAULT_MIN_FREE_MEMORY_MIB)
    if isinstance(memory, bool) or not isinstance(memory, (int, float)) or not math.isfinite(memory) or memory < 0:
        raise config.ConfigError("host.json: unityGuard.minFreeMemoryMiB must be a non-negative number (0 = off)")
    return GuardSettings(orphans, float(memory))


@dataclass(frozen=True)
class Proc:
    pid: int
    ppid: int
    #: The executable when the system names it (Windows), else the whole command line (ps).
    path: str
    command: str


# -- parsing what the system prints -------------------------------------------------------------------------------------------

_PS_LINE = re.compile(r"^\s*(\d+)\s+(\d+)\s+(.*?)\s*$")


def parse_ps(text: str) -> list[Proc]:
    """Output of `ps -axo pid=,ppid=,command=`."""
    found = []
    for line in text.splitlines():
        match = _PS_LINE.match(line)
        if match:
            found.append(Proc(int(match.group(1)), int(match.group(2)), match.group(3), match.group(3)))
    return found


def parse_cim_processes(text: str) -> list[Proc]:
    """Output of `Get-CimInstance Win32_Process | Select-Object ProcessId,ParentProcessId,ExecutablePath,CommandLine | ConvertTo-Json`
    (an array, or one object when only one process matched). A banner or a BOM around the JSON is skipped."""
    start = min((i for i in (text.find("["), text.find("{")) if i >= 0), default=-1)
    if start < 0:
        return []
    try:
        document, _ = json.JSONDecoder().raw_decode(text, start)
    except ValueError:
        return []
    items = document if isinstance(document, list) else [document]
    found = []
    for item in items:
        if not isinstance(item, dict):
            continue
        try:
            pid, ppid = int(item["ProcessId"]), int(item.get("ParentProcessId") or 0)
        except (KeyError, TypeError, ValueError):
            continue
        path = item.get("ExecutablePath") or ""
        found.append(Proc(pid, ppid, str(path), str(item.get("CommandLine") or path)))
    return found


def parse_vm_stat(text: str) -> float | None:
    """Free memory in MiB from `vm_stat`: free, inactive and speculative pages (what the system can hand out without paging)."""
    size = re.search(r"page size of (\d+) bytes", text)
    if size is None:
        return None
    pages = 0
    seen = False
    for label in ("free", "inactive", "speculative"):
        match = re.search(rf"^Pages {label}:\s+(\d+)\.?\s*$", text, re.MULTILINE)
        if match:
            pages += int(match.group(1))
            seen = True
    return pages * int(size.group(1)) / (1024 * 1024) if seen else None


def parse_meminfo(text: str) -> float | None:
    """Free memory in MiB from /proc/meminfo: `MemAvailable`, else free + buffers + cached."""
    values = {key: int(number) for key, number in re.findall(r"^(\w+):\s+(\d+)\s*kB", text, re.MULTILINE)}
    if "MemAvailable" in values:
        return values["MemAvailable"] / 1024
    if "MemFree" in values:
        return (values["MemFree"] + values.get("Buffers", 0) + values.get("Cached", 0)) / 1024
    return None


def parse_cim_memory(text: str) -> float | None:
    """`FreePhysicalMemory` (KB) as PowerShell prints it."""
    match = re.search(r"\d+", text or "")
    return int(match.group(0)) / 1024 if match else None


# -- recognising an Editor ----------------------------------------------------------------------------------------------------

_POSIX_EDITOR = re.compile(r"(?:/Unity\.app/Contents/MacOS/Unity|/Editor/Unity)(?:\s|$)")
# An Editor is `<install>\Editor\Unity.exe`. The Unity CLI (`unity.exe serve`, `unity.exe mcp`, the Hub's `resources\unity.exe`) is not one.
_WINDOWS_EDITOR = re.compile(r'(?:^|[\\/])Editor[\\/]Unity\.exe$', re.IGNORECASE)


def _first_word(command: str) -> str:
    """The program of a Windows command line: the quoted first part, else up to the first space."""
    text = command.strip()
    if text.startswith('"'):
        end = text.find('"', 1)
        return text[1:end] if end > 0 else text[1:]
    return text.split(None, 1)[0] if text else ""


def _posix_program(command: str) -> str | None:
    """The program a `ps` line starts with, or None when the line is some other program that only mentions an Editor (`sh -c ".../Unity"`,
    a queued `valtrion unity run --unity .../Unity`). The program is an absolute path that may contain spaces, but no further part of it
    starts a new word with `/`, `-` or a quote."""
    match = _POSIX_EDITOR.search(command)
    if match is None or not command.startswith("/"):
        return None
    prefix = command[:match.start()]
    if any(word.startswith(("/", "-", '"', "'")) for word in prefix.split()[1:]) or '"' in prefix or "'" in prefix:
        return None
    return command[:match.end()].rstrip()


def is_unity_editor(proc: Proc, os_name: str) -> bool:
    """A Unity Editor (also its asset-import workers, which are the same executable), not the Hub, a helper or a program that only has
    the Editor's path among its arguments. Only the program is looked at, never the arguments (they only tell, with `blocking_reason`,
    whether an Editor outside the leases blocks a run)."""
    if os_name == "windows":
        return bool(_WINDOWS_EDITOR.search(proc.path or _first_word(proc.command)))
    return _posix_program(proc.command) is not None


def _arguments(proc: Proc, os_name: str) -> str:
    """The command line of an Editor after its program ("" when the system gave only the program, as CIM does for a process whose
    command line it cannot read)."""
    command = proc.command or ""
    if os_name == "windows":
        text = command.strip()
        if text.startswith('"'):
            end = text.find('"', 1)
            return text[end + 1:] if end > 0 else ""
        if proc.path and text.lower().startswith(proc.path.lower()):
            return text[len(proc.path):]
        parts = text.split(None, 1)
        return parts[1] if len(parts) == 2 else ""
    program = _posix_program(command)
    return command[len(program):] if program else ""


# Loose on purpose (`"-runTests"`, `-executeMethod=X`): taking more Editors for batch jobs only blocks more.
BATCH_JOB = "a batch job"
_BATCH_JOB = re.compile(r"(?:^|[\s\"'])-(?:runTests|executeMethod)(?=[\s\"'=:]|$)", re.IGNORECASE)
_PROJECT_OPTION = re.compile(r"(?:^|\s)-projectPath\s+", re.IGNORECASE)


def _project_candidates(arguments: str) -> list[list[str]]:
    """What may be the value of each `-projectPath` (any case, as the Unity CLI writes `-projectpath`), one list per occurrence. A
    quoted value (Windows) is exact. `ps` prints the arguments joined by spaces, so a path with spaces cannot be told from the next
    argument: every prefix that ends before a word starting with `-`, and the whole rest, are candidates."""
    found = []
    for match in _PROJECT_OPTION.finditer(arguments):
        rest = arguments[match.end():]
        if rest.startswith('"'):
            end = rest.find('"', 1)
            found.append([rest[1:end]] if end > 1 else [])
            continue
        ends = [space.start() for space in re.finditer(r"\s+-", rest)] + [len(rest)]
        found.append([value for value in (rest[:end].strip() for end in ends) if value])
    return found


def project_key(path: "Path | str", os_name: str) -> str:
    """`path` in the form two spellings of one project folder share: resolved (links followed), NFC, and lower-cased where the file
    system ignores case (as the `unity-project` lease names it). A path with a NUL raises ValueError."""
    if "\0" in str(path):  # `realpath` of Python 3.14 on Windows returns such a path instead of raising
        raise ValueError("embedded null character in path")
    resolved = unicodedata.normalize("NFC", os.path.normcase(os.path.realpath(path)))
    return resolved.lower() if os_name in ("windows", "macos") else resolved


def _is_project_folder(text: str) -> bool:
    """An absolute path of a Unity project on this machine (it has `ProjectSettings`). A value cut short in the process list, or a
    parent folder taken for the project, is not one."""
    return os.path.isabs(text) and os.path.isdir(os.path.join(text, "ProjectSettings"))


def blocking_reason(proc: Proc, os_name: str, project: str | None) -> str | None:
    """Whether an Editor outside any lease blocks a run of the project whose `project_key` is `project`: a batch job (`-runTests`,
    `-executeMethod`: what a crashed run leaves behind), an Editor of the same project, and an Editor whose project cannot be read
    (no or a relative `-projectPath`, an unreadable command line, or a run that does not name its project) block; an Editor that holds
    another existing Unity project does not. Its memory still counts in the free-memory check."""
    command = proc.command or ""
    if "�" in command:
        return "its command line cannot be read"
    arguments = _arguments(proc, os_name)
    if _BATCH_JOB.search(arguments):
        return BATCH_JOB
    occurrences = _project_candidates(arguments)
    if not any(occurrences):
        return "its project cannot be read"
    if project is None:
        return "this run does not name its project"
    absolute = [value for values in occurrences for value in values if os.path.isabs(value)]
    try:  # a value the system cannot take as a path (a NUL, a lone surrogate) is not readable
        if any(project_key(value, os_name) == project for value in absolute):
            return "it holds this run's project"
        # One `-projectPath` naming another existing project; two of them leave open which one the Editor took.
        if len(occurrences) == 1 and any(_is_project_folder(value) for value in absolute):
            return None
    except (OSError, ValueError):
        pass
    return "its project cannot be read"


def project_name(proc: Proc, os_name: str) -> str:
    """The folder name of the project an Editor has open, as its command line gives it ("" when it names none)."""
    candidates = [value for values in _project_candidates(_arguments(proc, os_name)) for value in values]
    path = next((value for value in candidates if _is_project_folder(value)), candidates[0] if candidates else "")
    return re.split(r"[\\/]", path.rstrip("\\/"))[-1]


def _outermost_editor(proc: Proc, table: dict[int, Proc], os_name: str) -> Proc:
    """The Editor that started `proc` (an asset import worker is an Editor started by an Editor), or `proc` itself."""
    seen = {proc.pid}
    current = proc
    parent = table.get(current.ppid)
    while parent is not None and parent.pid not in seen and is_unity_editor(parent, os_name):
        seen.add(parent.pid)
        current = parent
        parent = table.get(current.ppid)
    return current


def editors_outside_leases(processes: Iterable[Proc], protected_pids: Iterable[int], os_name: str) -> list[Proc]:
    """Editors none of whose ancestors (nor itself) is in `protected_pids`: the holder processes of live leases and this process."""
    table = {proc.pid: proc for proc in processes}
    protected = set(protected_pids)
    outside = []
    for proc in table.values():
        if not is_unity_editor(proc, os_name):
            continue
        seen: set[int] = set()
        current: Proc | None = proc
        covered = False
        while current is not None and current.pid not in seen:
            if current.pid in protected:
                covered = True
                break
            seen.add(current.pid)
            current = table.get(current.ppid)
        if not covered:
            outside.append(proc)
    return sorted(outside, key=lambda item: item.pid)


def blocking_editors(processes: Iterable[Proc], protected_pids: Iterable[int], os_name: str,
                     project: str | None) -> tuple[list[tuple[Proc, str]], list[Proc]]:
    """The Editors outside the leases: (those that hold up a run of `project`, each with the reason; the others). `project` is a
    `project_key`; "" asks for the ones that hold up a run of any project. An import worker is not listed next to the Editor that started it."""
    processes = list(processes)
    table = {proc.pid: proc for proc in processes}
    blocking: list[tuple[Proc, str]] = []
    idle: list[Proc] = []
    for proc in editors_outside_leases(processes, protected_pids, os_name):
        outermost = _outermost_editor(proc, table, os_name)
        if outermost is not proc and _outermost_editor(outermost, table, os_name) is outermost:
            continue  # judged with `outermost`, which is in this list too: a lease that covered it would cover `proc`
        why = blocking_reason(outermost, os_name, project)
        if why is None:
            idle.append(proc)
        else:
            name = project_name(outermost, os_name)
            blocking.append((proc, f"{why} of project {name}" if name and why == BATCH_JOB else why))
    return blocking, idle


# -- the system -----------------------------------------------------------------------------------------------------------------

Runner = Callable[[Sequence[str], float], "str | None"]
#: Longest a single `ps`, `vm_stat` or PowerShell call may take (`SystemProbe.timeout_sec` lowers it when the wait budget is short).
PROBE_TIMEOUT_SEC = 30.0


#: Tried in this order for the probes' `LC_ALL`.
UTF8_LOCALES = ("en_US.UTF-8", "C.UTF-8")
_available_locales: "list[frozenset[str] | None]" = []


def _locale_key(name: str) -> str:
    """`C.UTF-8`, `C.utf8` and `c.UTF8` alike (glibc lists its locales as `C.utf8`, `en_US.utf8`)."""
    return re.sub(r"[^a-z0-9]", "", name.lower())


def available_locales() -> "frozenset[str] | None":
    """The locales this host has (`locale -a`, in a comparable form), read once; None when that cannot be told. Not
    `locale.setlocale`, which would switch the locale of every thread of this process for a moment."""
    if not _available_locales:
        names = None
        try:
            done = boundedrun.run(["locale", "-a"], capture_output=True, timeout=10, check=False)
            if done.returncode == 0:
                names = frozenset(_locale_key(line) for line in done.stdout.decode("utf-8", "replace").split())
        except (OSError, subprocess.SubprocessError):
            pass
        _available_locales.append(names)
    return _available_locales[0]


def utf8_locale() -> str | None:
    """The first of `UTF8_LOCALES` this host has, or None when it has none (or that cannot be told): then a POSIX probe may print a
    non-ASCII command line as `?` or escapes, and a check that matches a non-ASCII path in it cannot be trusted."""
    names = available_locales()
    if not names:
        return None
    return next((name for name in UTF8_LOCALES if _locale_key(name) in names), None)


def utf8_environment(os_name: str | None = None) -> dict | None:
    """The environment for a probe whose output must be UTF-8 on POSIX: `LC_ALL` set to the first UTF-8 locale the host has
    (`en_US.UTF-8`, else `C.UTF-8`; when neither is known to exist, macOS `en_US.UTF-8`, elsewhere `C.UTF-8`). Over SSH or under
    launchd the locale is often `C`, and then `ps` prints non-ASCII bytes vis-encoded (`M-P...`) and lsof as `\\xNN`, so a path
    with such characters would match nothing. None (inherit) on Windows."""
    os_name = os_name or core.local_os()
    if os_name == "windows":
        return None
    return {**os.environ, "LC_ALL": utf8_locale() or ("en_US.UTF-8" if os_name == "macos" else "C.UTF-8")}


def run_text(argv: Sequence[str], timeout_sec: float = PROBE_TIMEOUT_SEC) -> str | None:
    """Run a probe and return its standard output as text (UTF-8), or None when it failed. On Windows the child gets a console of
    its own (`CREATE_NO_WINDOW`): PowerShell switching its output encoding to UTF-8 must not switch the caller's console code page,
    which it shares otherwise and which stays switched after it exits."""
    options: dict = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {"env": utf8_environment()}
    try:
        result = boundedrun.run(list(argv), capture_output=True, timeout=timeout_sec, check=False, **options)
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    return result.stdout.decode("utf-8-sig", "replace")


class Probe:
    """What the check needs from the machine. `processes` and `free_memory_mib` return None when they cannot be read."""

    os_name: str

    def processes(self) -> list[Proc] | None:
        raise NotImplementedError

    def free_memory_mib(self) -> float | None:
        raise NotImplementedError


class SystemProbe(Probe):
    def __init__(self, os_name: str | None = None, runner: Runner = run_text, meminfo: Path = Path("/proc/meminfo")) -> None:
        self.os_name = os_name or core.local_os()
        self._run = runner
        self.timeout_sec = PROBE_TIMEOUT_SEC
        self._meminfo = meminfo

    def _powershell(self, command: str) -> str | None:
        shell = shutil.which("powershell") or shutil.which("pwsh") or "powershell"
        # Without this, redirected output is in the console's OEM code page, and every character outside it (a Cyrillic user
        # folder, so the default work root) arrives as `?`: a command line that names such a folder would match nothing. The
        # setting changes the code page of the console PowerShell runs in, so `run_text` gives it a console of its own.
        utf8 = "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
        return self._run([shell, "-NoProfile", "-NonInteractive", "-Command", utf8 + command], self.timeout_sec)

    def processes(self) -> list[Proc] | None:
        if self.os_name == "windows":
            text = self._powershell("Get-CimInstance Win32_Process | Select-Object ProcessId,ParentProcessId,ExecutablePath,CommandLine "
                                    "| ConvertTo-Json -Compress")
            return None if text is None else parse_cim_processes(text)
        text = self._run(["ps", "-axo", "pid=,ppid=,command="], self.timeout_sec)
        return None if text is None else parse_ps(text)

    def free_memory_mib(self) -> float | None:
        if self.os_name == "windows":
            text = self._powershell("(Get-CimInstance Win32_OperatingSystem).FreePhysicalMemory")
            return None if text is None else parse_cim_memory(text)
        if self.os_name == "macos":
            text = self._run(["vm_stat"], self.timeout_sec)
            return None if text is None else parse_vm_stat(text)
        try:
            return parse_meminfo(self._meminfo.read_text(encoding="utf-8"))
        except OSError:
            return None


#: Seconds between two looks at the process list and free memory while a run waits for them.
GUARD_POLL_SEC = 5.0
#: Seconds after taking its slot during which another Editor counts as starting in `unity run`: until then it may not have allocated
#: its memory, so the minimum free memory is reserved once more for it.
EDITOR_STARTUP_SEC = 120.0
#: Makes the probe when a caller names none. A seam for tests of the callers (the build stage, the Editor provider), which must not
#: depend on the Editors that happen to run on the machine.
probe_factory: Callable[[], Probe] = SystemProbe


def blocked_reason(
        manager: lease.LeaseManager, home: Path | None, wait_sec: float, say: Callable[[str], None] | None = None,
        abort: Callable[[], str | None] | None = None, probe: Probe | None = None, project: "Path | str | None" = None) -> str | None:
    """The settings of `host.json` and `wait_until_clear` in one call, for a caller that holds its leases already: None to go on, else the
    reason to end BLOCKED (a bad `unityGuard` setting is only a note: the checks are skipped). `project`: the Unity project the caller
    opens (see `check`)."""
    try:
        settings = load_settings(home, default_on=False)  # opt in with a unityGuard object in host.json
    except config.ConfigError as error:
        # A setting that cannot be read must not newly block builds that never asked for the check: it is a note, and no check is made.
        if say is not None:
            say(f"note: the pre-start Unity checks were skipped: {error}")
        return None
    return wait_until_clear(manager, settings, probe, wait_sec, GUARD_POLL_SEC, say, abort, project=project)


def wait_until_clear(
        manager: lease.LeaseManager, settings: GuardSettings, probe: Probe | None, wait_sec: float, poll_sec: float = GUARD_POLL_SEC,
        say: Callable[[str], None] | None = None, abort: Callable[[], str | None] | None = None,
        monotonic: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep,
        project: "Path | str | None" = None) -> str | None:
    """Wait, at most `wait_sec`, until no Unity Editor runs outside a lease and enough memory is free; None when clear, else the reason.
    The caller holds its own leases meanwhile (so its Editor is below a lease holder, never an orphan). `abort` returns a reason to stop
    at once (a lost lease). `say` receives the notices (a note about a check that cannot be made, and a waiting line every 30 s)."""
    probe = probe or probe_factory()
    deadline = monotonic() + max(0.0, wait_sec)
    noted: set[str] = set()
    last_notice: float | None = None
    while True:
        why = abort() if abort is not None else None
        if why:
            return why
        holders = [item.record.pid for item in manager.list_all() if item.state == "held" and item.record is not None]
        if isinstance(probe, SystemProbe):
            probe.timeout_sec = max(5.0, min(PROBE_TIMEOUT_SEC, deadline - monotonic()))  # a probe never outlasts the wait by much
        problem, notes = check(probe, settings, holders, project)
        for note in notes:
            if note not in noted:
                noted.add(note)
                if say is not None:
                    say(f"note: {note}")
        if problem is None:
            return None
        now = monotonic()
        if now >= deadline:
            return problem
        if say is not None and (last_notice is None or now - last_notice >= lease.WAIT_NOTICE_SEC):
            last_notice = now
            say(f"waiting (both leases are held): {problem}")
        sleep(min(poll_sec, max(0.0, deadline - now)))


class Gate:
    """The pre-start checks as a `precondition` of `LeaseManager.acquire_slot`: it returns the reason to wait, or None to go on.

    It is asked before the caller holds an Editor slot, so a run that waits for an Editor outside the leases (or for free memory) leaves
    its slot to others instead of keeping it idle. A refusal is remembered for `poll_sec`, so a caller that retries every second does not
    start a process listing each time; a pass is never remembered (the checks are made again once the slot is taken).
    `reserve_session` adds one minimum-memory allowance per other Editor slot taken less than `EDITOR_STARTUP_SEC` ago, excluding that
    session itself: such an Editor may not have allocated its memory yet, so the free memory it will use still looks free. An Editor
    that started earlier is already counted by the free memory and gets no allowance. `project`: the Unity project the caller opens
    (see `check`)."""

    def __init__(self, manager: lease.LeaseManager, settings: GuardSettings, probe: Probe | None = None, poll_sec: float = GUARD_POLL_SEC,
                 say: Callable[[str], None] | None = None, monotonic: Callable[[], float] = time.monotonic,
                 reserve_session: str | None = None, clock: Callable[[], datetime] = core.now,
                 project: "Path | str | None" = None) -> None:
        self._project = project
        self._reserve_session = reserve_session
        self._clock = clock
        self._manager = manager
        self._settings = settings
        self._probe = probe
        self._poll_sec = poll_sec
        self._say = say
        self._monotonic = monotonic
        self._noted: set[str] = set()
        self._refused_until = 0.0
        self._refusal: str | None = None

    @property
    def active(self) -> bool:
        return self._settings.orphan_editors or self._settings.min_free_memory_mib > 0

    def __call__(self) -> str | None:
        if not self.active:
            return None
        now = self._monotonic()
        if self._refusal is not None and now < self._refused_until:
            return self._refusal
        self._probe = self._probe or probe_factory()
        held = [item.record for item in self._manager.list_all() if item.state == "held" and item.record is not None]
        holders = [record.pid for record in held]
        settings = self._settings
        if self._reserve_session is not None:
            starting = sum(1 for record in held if record.resource.startswith(lease.UNITY_EDITOR_RESOURCE + ":slot")
                           and record.session != self._reserve_session and self._starting(record))
            settings = GuardSettings(settings.orphan_editors, settings.min_free_memory_mib * (1 + starting))
        problem, notes = check(self._probe, settings, holders, self._project)
        for note in notes:
            if note not in self._noted:
                self._noted.add(note)
                if self._say is not None:
                    self._say(f"note: {note}")
        self._refusal = problem
        self._refused_until = now + self._poll_sec
        return problem

    def _starting(self, record: lease.LeaseRecord) -> bool:
        """Whether the Editor of a slot may still be starting: the slot was taken less than `EDITOR_STARTUP_SEC` ago (a time that cannot
        be read counts as starting)."""
        try:
            age = (self._clock() - core.parse_utc(record.acquired_utc)).total_seconds()
        except ValueError:
            return True
        return age < EDITOR_STARTUP_SEC


def build_gate(manager: lease.LeaseManager, home: Path | None, say: Callable[[str], None] | None = None, probe: Probe | None = None,
               default_on: bool = False, project: "Path | str | None" = None) -> Gate | None:
    """The gate for the `unityGuard` setting of host.json, or None when the checks are off. A setting that cannot be read is a note
    and no check (it must not newly block builds that never asked for the check)."""
    try:
        settings = load_settings(home, default_on=default_on)
    except config.ConfigError as error:
        if say is not None:
            say(f"note: the pre-start Unity checks were skipped: {error}")
        return None
    gate = Gate(manager, settings, probe, say=say, project=project)
    return gate if gate.active else None


def check(probe: Probe, settings: GuardSettings, protected_pids: Iterable[int],
          project: "Path | str | None" = None) -> tuple[str | None, list[str]]:
    """(reason the run must wait or be BLOCKED, or None; notes about checks that could not be made, and about Editors outside the
    leases that do not block). `project` is the Unity project the run opens; without it every Editor outside the leases blocks."""
    notes: list[str] = []
    reasons: list[str] = []
    if settings.orphan_editors:
        processes = probe.processes()
        if processes is None:
            notes.append("the process list could not be read; Unity Editors outside a lease were not checked")
        else:
            try:
                key = project_key(project, probe.os_name) if project is not None else None
            except (OSError, ValueError):  # a project path the system cannot take: every Editor outside the leases blocks
                key = None
            blocking, idle = blocking_editors(processes, set(protected_pids) | {os.getpid()}, probe.os_name, key)
            if blocking:
                listed = "; ".join(f"pid {p.pid}, {why} ({p.command[:_COMMAND_LIMIT]})" for p, why in blocking[:5])
                more = f" and {len(blocking) - 5} more" if len(blocking) > 5 else ""
                reasons.append(f"a Unity Editor runs outside any lease: {listed}{more}; Unity work that Valtrion did not start is "
                               "waited for: it may be somebody's running job, so leave it and this check alone")
            if idle:
                pids = ", ".join(str(p.pid) for p in idle[:5]) + (f" and {len(idle) - 5} more" if len(idle) > 5 else "")
                notes.append(f"Unity Editors of other projects run outside any lease (pid {pids}); they do not block this run, "
                             "their memory counts in the free-memory check")
    if settings.min_free_memory_mib > 0:
        free = probe.free_memory_mib()
        if free is None:
            notes.append("the free memory could not be read; it was not checked")
        elif free < settings.min_free_memory_mib:
            reasons.append(f"only {free:.0f} MiB of memory are free, {settings.min_free_memory_mib:.0f} MiB are needed "
                           "(host.json unityGuard.minFreeMemoryMiB)")
    return ("; ".join(reasons) or None), notes
