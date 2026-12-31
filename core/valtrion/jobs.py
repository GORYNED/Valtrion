"""Detached jobs: `valtrion job start|status|watch|cancel`.

A job runs in its own process (the runner) on the host that owns the resources, so a dropped SSH connection or a closed terminal
never changes its outcome. State is `job.json` (`gdv.job/1`, rewritten atomically) plus `events.jsonl` (`gdv.event/1`,
append-only) in the run folder `<artifactsRoot>/<project>/<sha8>/<runId>/`. A watcher reads these from a byte offset and judges
progress from the age of the last event, never from the liveness of its own connection.

Detaching: Windows uses `CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP` (a hidden console of its own, which a venv launcher's second python.exe inherits instead of opening a window; and breaks away from a parent Job Object when allowed);
macOS uses a one-shot launchd agent, in the `user` domain or the `gui` domain for steps that need the login keychain; other
systems use `setsid`.
"""

from __future__ import annotations

import contextlib
import json
import math
import os
import plistlib
import shutil
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, ContextManager, Mapping, Sequence

from . import artifacts, boundedrun, constants, core, lease, nowindow, outputs, remote, supervise, unityguard, workroot
from .artifacts import RunLayout

EVENT_TYPES = (
    "job.started", "job.finished", "step.started", "step.finished", "progress", "stall.detected", "timeout.detected",
    "lease.acquired", "lease.released", "log")
JOB_KINDS = ("run", "pipeline", "build", "install", "collect")
DEFAULT_LEASE_TTL_SEC = 120
STARTUP_WAIT_SEC = 15.0
ADAPTER_LOG_FOLDERS = ("logs", "build-logs")  # written beside the build output by the macOS and Windows (logs) and iOS (build-logs) adapters
STARTUP_GRACE_SEC = 120.0  # a job younger than this with no verified runner yet is still starting
_FLUSH_INTERVAL_SEC = 1.0
LIVENESS_AGE_SEC = 1.0  # a watcher asks whether the runner is alive only after this long without an event
#: How much longer than the stall window a watcher waits for a runner that is alive: the runner reports progress every 15 s and a wait
#: for a lease every 30 s, and it judges the stall of its own command, so silence between two reports is not a stall.
ALIVE_RUNNER_GRACE_SEC = 120.0


class JobError(Exception):
    """A permanent job problem (unknown job, unreadable state); not a transport failure."""


# -- store ------------------------------------------------------------------------------------------------------------------


def index_path(job_id: str, home: Path | None = None) -> Path:
    return (home or core.valtrion_home()) / "jobs" / f"{core.safe_segment(job_id)}.json"


def find_job_directory(job_id: str, home: Path | None = None) -> Path:
    try:
        return Path(core.read_json(index_path(job_id, home))["dir"])
    except (OSError, ValueError, KeyError) as error:
        raise JobError(f"unknown job {job_id!r}") from error


def work_cleanup_blocker(spec: Mapping[str, Any]) -> str | None:
    """Why the job's work directories must stay (same rules for the runner's own cleanup and for `cancel`), or None. A command
    job's diagnostics are in the run folder by construction (console log and events); a pipeline job must have saved its
    result first, as `artifacts.cleanup_run` requires of the temporary paths it removes."""
    layout = RunLayout(Path(spec["artifactsRoot"]), spec["project"], spec["sha8"], spec["jobId"])
    if not spec.get("cleanup", True):
        return "cleanup is disabled for this job"
    if (layout.directory / artifacts.RETAINED_MARKER).exists():
        return "the run is retained"
    if spec["payload"]["type"] == "pipeline" and not layout.result.exists():
        return "results are not saved yet (result.json is missing)"
    base = workroot.WorkRoots(Path(spec["workRoot"])).job(spec["jobId"]).base
    for item in spec.get("protectedPaths", []):
        if artifacts._overlap(base.resolve(), [Path(item)]) is not None:
            return f"they overlap the protected path {item}"
    return None


def save_adapter_logs(spec: Mapping[str, Any]) -> str | None:
    """Platform adapters write their build logs to a `logs` folder beside the build output, which is the job directory when the
    build lives in the work root. Copy it to the run folder (same relative name, `logs`) before the directory goes; returns a
    message when the copy failed, else None."""
    base = workroot.WorkRoots(Path(spec["workRoot"])).job(spec["jobId"]).base
    run_folder = RunLayout(Path(spec["artifactsRoot"]), spec["project"], spec["sha8"], spec["jobId"]).directory
    for name in ADAPTER_LOG_FOLDERS:
        if not (base / name).is_dir():
            continue
        try:
            shutil.copytree(base / name, run_folder / name, dirs_exist_ok=True)
        except OSError as error:
            return f"build logs could not be saved to the run folder: {error}"
    return None


def kept_work_reason(job_id: str, home: Path | None = None) -> str | None:
    """Why the job's work directories are kept on purpose (retained run, protected path, cleanup off, unsaved pipeline result);
    None for an unknown job or one with nothing to keep. The sweep consults this before removing a directory. For an inbox folder
    (a caller's files, named by the job that was started with it) the reason is that a running job still reads it."""
    if job_id.startswith(workroot.INBOX_PREFIX):
        for active in active_job_ids(home):
            try:
                if JobStore(find_job_directory(active, home)).read_spec()["payload"].get("inbox") == job_id:
                    return "a running job reads it"
            except (JobError, OSError, KeyError):
                continue
        return None
    try:
        spec = JobStore(find_job_directory(job_id, home)).read_spec()
        reason = work_cleanup_blocker(spec) if spec.get("workRoot") else None
        # Unsaved results only hold the directories back for the hours the sweep waits anyway; they are not kept for ever.
        return None if reason and reason.startswith("results are not saved") else reason
    except (JobError, OSError, KeyError):
        return None


def _declared(spec: Mapping[str, Any]) -> tuple[Path | None, list[str]]:
    """The working directory and the output paths a job declared for removal (`cleanupPaths`), or (None, [])."""
    declared = spec.get("cleanupPaths") or {}
    base = declared.get("base")
    return (Path(base) if base else None), [str(item) for item in declared.get("paths") or []]


def output_users(target: Path, job_id: str, home: Path | None = None, probe: Callable[[str], "str | None"] | None = None) -> str | None:
    """Why something other than job `job_id` uses `target` right now, or None: a live `unity-project:` lease of `target` or of a folder
    it lies in held by another session, another active job whose working directory is `target`, lies inside it or contains it, or another active
    job that declared an overlapping output path (that job removes it itself)."""
    resolved = target.resolve()
    if probe is None:
        manager = lease.LeaseManager(home)

        def probe(resource: str) -> str | None:
            status = manager.status(resource)
            if status.state != "held" or status.record is None or status.record.session == job_id:
                return None
            return f"{resource} is {status.record.describe()}"
    for folder in (target, *target.parents):
        reason = probe(lease.unity_project_resource(folder))
        if reason:
            return f"the lease {reason}"
    for other in active_job_ids(home):
        if other == job_id:
            continue
        try:
            spec = JobStore(find_job_directory(other, home)).read_spec()
        except (JobError, OSError, KeyError):
            continue
        payload = spec.get("payload") or {}
        base, paths = _declared(spec)
        for folder in filter(None, (payload.get("cwd"), payload.get("projectDir"), base)):
            used = Path(folder).resolve()
            # Its working directory is the path, lies inside it, or contains it (it may be writing into the path right now). A folder the
            # job was merely started from, without --cwd, may be a whole workspace: that it contains the path says nothing.
            contains = artifacts._is_within(resolved, used) and not payload.get("cwdDefault")
            if used == resolved or artifacts._is_within(used, resolved) or contains:
                return f"the running job {other} works in {folder}"
        for item in paths if base is not None else []:
            declared = (base / item).resolve()
            if declared == resolved or artifacts._is_within(declared, resolved) or artifacts._is_within(resolved, declared):
                return f"the running job {other} declares {item} as an output too"
    return None


def clean_declared_outputs(spec: Mapping[str, Any], job_id: str, home: Path | None = None,
                           probe: Callable[[str], "str | None"] | None = None) -> dict | None:
    """Remove the outputs the job declared (`job start --cleanup`, run stage `cleanup`) when it ends; returns the record for job.json
    and result.json (`{base, removed, kept, refused}`), or None when the job declared none."""
    base, paths = _declared(spec)
    if base is None or not paths:
        return None
    keep = None
    if not spec.get("cleanup", True):
        keep = "cleanup is disabled for this job"
    else:
        try:
            run = RunLayout(Path(spec["artifactsRoot"]), spec["project"], spec["sha8"], job_id).directory
            if (run / artifacts.RETAINED_MARKER).exists():
                keep = "the run is retained"
        except KeyError:
            pass
    record = outputs.remove_declared(base, paths, lambda target: output_users(target, job_id, home, probe), keep,
                                     [Path(item) for item in spec.get("protectedPaths", [])])
    return record.to_document()


def active_job_ids(home: Path | None = None, now: Callable[[], datetime] = core.now) -> list[str]:
    """Ids of jobs whose runner is verifiably alive, or that were created moments ago and are still starting (their work
    directories must not be swept). A job left `running` by a killed runner or a reboot is not active."""
    folder = (home or core.valtrion_home()) / "jobs"
    active = []
    for entry in sorted(folder.glob("*.json")) if folder.is_dir() else []:
        try:
            directory = Path(core.read_json(entry)["dir"])
            job = core.read_json(directory / "job.json")
            if job_is_live(directory, job, now):
                active.append(entry.stem)
        except (OSError, ValueError, KeyError):
            continue
    return active


def job_is_live(directory: Path, job: Mapping[str, Any], now: Callable[[], datetime] = core.now) -> bool:
    """Whether the job recorded in `job.json` (`job`, of the run folder `directory`) is still going: it is `queued` or `running` and its
    runner is verifiably alive, or it was updated moments ago and is still starting. A job left `running` by a killed runner is not."""
    if job.get("state") not in ("queued", "running"):
        return False
    if _runner_is_ours(JobStore(directory), job.get("pid")) is not False:
        return True
    return (now() - core.parse_utc(job["updatedUtc"])).total_seconds() < STARTUP_GRACE_SEC


class JobFoldersUnreadable(ValueError):
    """The spec of an active job cannot be read, so the folders it works in are unknown: a cleanup must then remove nothing."""


def active_job_folders(home: Path | None = None, active: Sequence[str] | None = None) -> list[str]:
    """The folders the active jobs work in (`payload.projectDir` and `payload.cwd` of each spec): a cleanup must not remove them,
    whether or not the job holds a lease on them yet (one waiting for disk space holds none). `active` is the list of active job
    ids when the caller already has it. A job whose index entry is gone (it has just ended) is skipped; an indexed job whose spec
    cannot be read raises JobFoldersUnreadable (fail safe). A relative folder is resolved where the runner resolves it: its working
    directory is the job's folder, or on macOS the work root's `launchd` folder; both are returned."""
    folders: list[str] = []
    for job_id in (active_job_ids(home) if active is None else active):
        if not index_path(job_id, home).exists():
            continue
        try:
            directory = find_job_directory(job_id, home)
            spec = JobStore(directory).read_spec()
            payload = spec.get("payload") or {}
            if not isinstance(payload, dict):
                raise ValueError("payload is not an object")
        except (JobError, OSError, ValueError, AttributeError, KeyError) as error:
            raise JobFoldersUnreadable(f"the spec of the active job {job_id} cannot be read ({error})") from error
        bases = [directory]
        if spec.get("workRoot"):
            bases.append(workroot.WorkRoots(Path(spec["workRoot"])).launchd)
        for key in ("projectDir", "cwd"):
            value = payload.get(key)
            if not isinstance(value, str) or not value:
                continue
            if Path(value).is_absolute():
                folders.append(value)
            else:
                folders.extend(str(base / value) for base in bases)
    return folders


def prune_index(artifacts_root: Path, home: Path | None = None, dry_run: bool = False) -> list[str]:
    """Remove index entries (`<home>/jobs/<jobId>.json`) whose run folder no longer exists (`valtrion gc` removed it): the index
    is read in full by `active_job_ids`, so it must not grow for ever. Only an entry that lies under `artifacts_root` is judged, and
    only while that root is readable (an unmounted or hung volume would otherwise look like "everything is gone"); the entry of an
    active job is never removed. Returns the removed job ids."""
    folder = (home or core.valtrion_home()) / "jobs"
    removed: list[str] = []
    if not folder.is_dir() or not artifacts_root.is_dir():
        return removed
    try:
        root = artifacts_root.resolve()
        next(artifacts_root.iterdir(), None)  # the root answers
    except OSError:
        return removed
    active = set(active_job_ids(home))
    for entry in sorted(folder.glob("*.json")):
        if entry.stem in active:
            continue
        try:
            directory = Path(core.read_json(entry, attempts=2)["dir"])
        except FileNotFoundError:
            continue
        except (OSError, ValueError, KeyError, TypeError):
            continue  # unreadable now (being written), or not an index entry: keep it
        try:
            directory.resolve().relative_to(root)
        except (OSError, ValueError):
            continue  # another artifacts root: not ours to judge
        if directory.exists():
            continue
        if not dry_run:
            try:
                entry.unlink()
            except OSError:
                continue
        removed.append(entry.stem)
    return removed


def new_job_id(label: str, sha8: str, moment: datetime | None = None) -> str:
    stamp = (moment or core.now()).strftime("%Y%m%dT%H%M%S") + "Z"
    return core.safe_identifier(f"{stamp}-{core.safe_segment(label, 'job', 40)}-{sha8}")


def job_document(
        job_id: str, kind: str, state: str, status: str | None, reason: str | None, created: str, updated: str, host: str,
        command: Sequence[str], stall_sec: float, timeout_sec: float, last_progress: str, events_offset: int, pid: int | None = None,
        result_path: str | None = None, phase: str | None = None, cleanup: Mapping[str, Any] | None = None) -> dict:
    document: dict[str, Any] = {
        "schema": "gdv.job/1", "jobId": job_id, "kind": kind, "state": state, "status": status, "reason": reason,
        "createdUtc": created, "updatedUtc": updated, "host": host, "command": [part for part in command if part] or ["-"],
        "watchdog": {"stallSec": max(1, math.ceil(stall_sec)), "timeoutSec": max(1, math.ceil(timeout_sec)), "lastProgressUtc": last_progress},
        "eventsOffset": events_offset}
    if pid:
        document["pid"] = pid
    if result_path:
        document["resultPath"] = result_path
    if phase:
        document["phase"] = phase
    if cleanup is not None:
        document["cleanup"] = dict(cleanup)
    return document


class JobStore:
    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.job_json = directory / "job.json"
        self.events = directory / "events.jsonl"
        self.spec = directory / "spec.json"
        self.result = directory / "result.json"
        self.console = directory / "console.log"
        self.cancel = directory / "cancel.requested"

    def read_job(self) -> dict:
        try:
            return core.read_json(self.job_json)
        except (OSError, ValueError) as error:
            raise JobError(f"cannot read {self.job_json}: {error}") from error

    def read_spec(self) -> dict:
        try:
            return core.read_json(self.spec)
        except (OSError, ValueError) as error:
            raise JobError(f"cannot read {self.spec}: {error}") from error


class EventLog:
    """The single writer of events.jsonl for a job: the runner process."""

    def __init__(self, store: JobStore, job_id: str, clock: Callable[[], str] = core.utc_now) -> None:
        self._store = store
        self._job_id = job_id
        self._clock = clock
        self._lock = threading.Lock()
        try:
            self._seq = sum(1 for _ in open(store.events, "rb"))
        except FileNotFoundError:
            self._seq = 0
        self.offset = store.events.stat().st_size if store.events.exists() else 0
        self.last_utc = clock()

    def emit(self, event_type: str, message: str | None = None, step: str | None = None, status: str | None = None,
             data: Mapping[str, Any] | None = None) -> int:
        if event_type not in EVENT_TYPES:
            raise ValueError(f"unknown event type {event_type!r}")
        with self._lock:
            document: dict[str, Any] = {"schema": "gdv.event/1", "seq": self._seq, "utc": self._clock(), "jobId": self._job_id, "type": event_type}
            if step:
                document["step"] = step
            if status:
                document["status"] = status
            if message:
                document["message"] = message
            if data:
                document["data"] = dict(data)
            self._seq += 1
            self.offset = core.append_line(self._store.events, json.dumps(document, separators=(",", ":"), ensure_ascii=False))
            self.last_utc = document["utc"]
            return self.offset


def read_events(path: Path, from_offset: int, max_bytes: int = 256 * 1024) -> tuple[list[str], int]:
    """Whole lines from `from_offset`; the offset after the last whole line returned (a partial line is left for next time).
    A line longer than the chunk is read by growing the chunk, so the watcher never sticks in front of it."""
    limit = 64 * 1024 * 1024
    while True:
        try:
            with open(path, "rb") as handle:
                handle.seek(max(0, from_offset))
                chunk = handle.read(max_bytes)
        except FileNotFoundError:
            return [], max(0, from_offset)
        end = chunk.rfind(b"\n")
        if end >= 0 or len(chunk) < max_bytes or max_bytes >= limit:
            break
        max_bytes *= 4
    if end < 0:
        return [], max(0, from_offset)
    lines = [line.decode("utf-8", "replace") for line in chunk[: end + 1].splitlines() if line.strip()]
    return lines, max(0, from_offset) + end + 1


def last_event_utc(path: Path) -> str | None:
    try:
        with open(path, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            handle.seek(max(0, handle.tell() - 8192))
            tail = handle.read()
    except OSError:
        return None
    for line in reversed(tail.splitlines()):
        try:
            return json.loads(line)["utc"]
        except (ValueError, KeyError, TypeError):
            continue
    return None


def tail_info(directory: Path, from_offset: int, root: Path | None = None, now: Callable[[], datetime] = core.now) -> dict:
    """What a watcher needs in one short call: new events, the job state and the age of the last event (host clock)."""
    store = JobStore(directory)
    job = store.read_job()
    lines, next_offset = read_events(store.events, from_offset)
    newest = max(filter(None, [last_event_utc(store.events), job["updatedUtc"], job["createdUtc"]]), key=core.parse_utc)
    age = max(0.0, (now() - core.parse_utc(newest)).total_seconds())
    info: dict[str, Any] = {
        "jobId": job["jobId"], "state": job["state"], "status": job["status"], "reason": job["reason"],
        "stallSec": job["watchdog"]["stallSec"], "timeoutSec": job["watchdog"]["timeoutSec"], "pid": job.get("pid"),
        "lines": lines, "nextOffset": next_offset, "ageSec": round(age, 3), "serverUtc": core.format_utc(now()), "dir": str(directory)}
    if job["state"] in ("queued", "running") and not lines and age >= LIVENESS_AGE_SEC:
        for process in _DETACHED:
            process.poll()  # a runner this process started and that was killed stays a zombie, which looks alive, until it is asked for
        info["runnerAlive"] = _runner_is_ours(store, job.get("pid")) is not False
    if root is not None:
        try:
            info["relDir"] = directory.resolve().relative_to(root.resolve()).as_posix()
        except ValueError:
            pass
    return info


# -- runner (the detached process) ------------------------------------------------------------------------------------------


@dataclass
class JobContext:
    """What a payload may use while the runner executes it."""

    store: JobStore
    events: EventLog
    spec: dict
    job_id: str
    flush: Callable[[], None]
    cancelled: Callable[[], bool]
    layout: RunLayout
    acquire: Callable[[Mapping[str, Any]], "str | None"]
    home: Path | None = None
    state: dict = field(default_factory=dict)
    work: workroot.JobDirs | None = None  # the job's disposable directories under the work root, when it has one
    #: Leases the job took and could no longer renew (taken over, or removed by hand). Work that needed them must not continue.
    lost_leases: Callable[[], list[str]] = field(default=lambda: [])
    #: Give back one lease taken with `acquire` (`{resource}` as it was named there); returns whether it was held and released.
    release: Callable[[Mapping[str, Any]], bool] = field(default=lambda item: False)
    #: The reason a resource is held by someone else right now (a live lease), or None when it is free; takes nothing.
    probe: Callable[[str], "str | None"] = field(default=lambda resource: None)
    #: Record what the job is doing (`waiting-build`, `building`, `waiting-device`, `on-device`) in job.json and as an event;
    #: None clears it.
    set_phase: Callable[["str | None"], None] = field(default=lambda phase: None)
    #: A context manager around a wait for something other than a lease (free disk space): its time does not count against the
    #: pipeline timeout, like the time spent waiting for a lease.
    wait_clock: Callable[[], ContextManager] = field(default=contextlib.nullcontext)


class _Runner:
    def __init__(self, directory: Path, home: Path | None, leases: lease.LeaseManager | None) -> None:
        self.store = JobStore(directory)
        self.home = home
        self.spec = self.store.read_spec()
        self.job_id = self.spec["jobId"]
        self.events = EventLog(self.store, self.job_id)
        self.leases = leases or lease.LeaseManager(home, host_id=self.spec["host"]["id"])
        self.created = self.store.read_job()["createdUtc"]
        watchdog = self.spec["watchdog"]
        self.stall_sec = float(watchdog["stallSec"])
        self.timeout_sec = float(watchdog["timeoutSec"])
        self.last_progress = core.utc_now()
        self.state, self.status, self.reason = "running", None, None
        self._flushed = 0.0
        self.keeper: lease.LeaseKeeper | None = None
        self._waited_sec = 0.0
        self._wait_since: float | None = None
        self.phase: str | None = None
        #: The lease each `acquire_one` resource name resolved to (a counted resource becomes one of its slots), for `release_one`.
        self.taken: dict[str, str] = {}
        #: Resources the job was started with (`spec.leases`): held for the whole job, never released by a stage.
        self.pinned: set[str] = set()
        #: What became of the declared outputs (`cleanupPaths`) when the job ended; recorded in job.json and result.json.
        self.output_cleanup: dict | None = None

    def set_phase(self, phase: str | None) -> None:
        """What the job is doing now, in job.json (`phase`) and as a `progress` event with `data.phase`. Cleared with None."""
        if phase == self.phase:
            return
        self.phase = phase
        self.last_progress = core.utc_now()
        self.events.emit("progress", f"phase: {phase}" if phase else "phase cleared", data={"phase": phase})
        self.flush(force=True)

    def build_log_bytes(self) -> int:
        """Total size of the build logs the adapters write beside the build output (`ADAPTER_LOG_FOLDERS`): it grows while Unity or
        xcodebuild work, so a watcher can tell a quiet but busy build from a stuck one. 0 when there are none."""
        dirs = self.work_dirs()
        base = dirs.base if dirs is not None else self.store.directory
        total = 0
        for name in ADAPTER_LOG_FOLDERS:
            try:
                for item in (base / name).iterdir():
                    if item.is_file():
                        total += item.stat().st_size
            except OSError:
                continue
        return total

    def lease_wait_elapsed(self) -> float:
        """Seconds this job has spent acquiring leases (a wait in progress included). The pipeline timeout does not count them: a wait
        is bounded by `--lease-wait` alone, and work that has not started cannot use up the time meant for it."""
        since = self._wait_since
        return self._waited_sec + (time.monotonic() - since if since is not None else 0.0)

    @contextlib.contextmanager
    def waiting(self):
        """A wait that is not work (free disk space): counted like a lease wait, so the pipeline timeout does not run during it."""
        self._wait_since = time.monotonic()
        try:
            yield
        finally:
            # added before the wait is marked over: the watch thread may count it twice for a moment, never not at all
            self._waited_sec += time.monotonic() - self._wait_since
            self._wait_since = None

    def command_environment(self) -> dict | None:
        """The payload's own `env` (which replaces the environment, as before) or, for a job with a work root, this process's
        environment plus the `GDV_*` job directories; None leaves the child with the runner's environment."""
        explicit = self.spec["payload"].get("env")
        if explicit is not None:
            return explicit
        extra = self.spec.get("jobEnv")
        return {**os.environ, **extra} if extra else None

    def command(self) -> list[str]:
        payload = self.spec["payload"]
        return list(payload["argv"]) if payload["type"] == "command" else ["pipeline", str(payload["file"])]

    def flush(self, force: bool = False) -> None:
        if not force and time.monotonic() - self._flushed < _FLUSH_INTERVAL_SEC:
            return
        self._flushed = time.monotonic()
        result = str(self.store.result) if self.store.result.exists() else None
        core.atomic_write_json(self.store.job_json, job_document(
            self.job_id, self.spec["kind"], self.state, self.status, self.reason, self.created, core.utc_now(),
            self.spec["host"]["id"], self.command(), self.stall_sec, self.timeout_sec, self.last_progress, self.events.offset,
            os.getpid(), result, self.phase if self.state == "running" else None, self.output_cleanup))

    def on_supervise_event(self, event_type: str, message: str, data: dict) -> None:
        if event_type in ("progress", "log"):
            self.last_progress = core.utc_now()
        self.events.emit(event_type if event_type in EVENT_TYPES else "log", message, data=data)
        self.flush()

    def acquire_leases(self) -> str | None:
        """Take every lease the job needs; returns the BLOCKED reason (naming the holder) or None."""
        for item in self.spec.get("leases", []):
            reason = self.acquire_one(item)
            if reason:
                return f"BLOCKED: {reason}"
            self.pinned.add(item["resource"])
        return None

    def acquire_one(self, item: Mapping[str, Any]) -> str | None:
        """Take one more lease (`{resource}` or `{resource, slots}`) for the rest of the job; returns the reason it is blocked."""
        ttl = int(self.spec.get("leaseTtlSec", DEFAULT_LEASE_TTL_SEC))
        owner, pid = self.spec.get("owner") or "valtrion", os.getpid()
        if self.keeper is None:
            self.keeper = lease.LeaseKeeper(self.leases, self.job_id, pid, max(1.0, ttl / 3), owner)
            self.keeper.start()
        wait = float(self.spec.get("leaseWaitSec", 0))
        purpose = self.spec.get("purpose") or f"valtrion job {self.job_id}"
        resource = item["resource"]

        def waiting(reason: str, waited_sec: float) -> None:
            self.events.emit("log", lease.waiting_message(reason, waited_sec), data={"resource": resource, "holder": reason, "waitedSec": round(waited_sec, 1)})

        slots = item.get("slots")
        if slots is None and resource == lease.UNITY_EDITOR_RESOURCE:
            try:
                slots = lease.unity_editor_capacity(self.home)  # the host's total, so every claimant counts the same slots
            except ValueError as error:  # a broken host.json blocks the job like the CLI does
                return str(error)
        gate = None
        if slots is not None and resource == lease.UNITY_EDITOR_RESOURCE:
            # host.json unityGuard: no Editor outside a lease and enough free memory, checked before the slot is held (off without it)
            # `project` (the folder the Editor opens) lets an idle Editor of another project pass; without it every Editor outside a
            # lease blocks
            gate = unityguard.build_gate(self.leases, self.home, lambda text: self.events.emit("log", text, data={"resource": resource}),
                                         project=item.get("project") or None)
        self._wait_since = time.monotonic()  # the time spent here is a wait for someone else: it does not count against the timeout
        try:
            if slots is not None:
                outcome = self.leases.acquire_slot(resource, int(slots), owner, self.job_id, ttl, purpose, pid, wait_sec=wait, on_wait=waiting,
                                                   precondition=gate)
            else:
                # `worktree` names the folder the lease guards (a project lease), so a cleanup can see it from any depth
                outcome = self.leases.acquire(resource, owner, self.job_id, ttl, purpose, pid, worktree=str(item.get("worktree") or ""),
                                              wait_sec=wait, on_wait=waiting)
        finally:
            self._waited_sec += time.monotonic() - self._wait_since
            self._wait_since = None
        if not outcome.acquired:
            return outcome.reason
        self.keeper.add(outcome.lease.resource)
        self.taken[resource] = outcome.lease.resource
        self.events.emit("lease.acquired", outcome.lease.resource, data={
            "resource": outcome.lease.resource, "reclaimedStale": outcome.reclaimed.describe() if outcome.reclaimed else None})
        return None

    def release_one(self, item: Mapping[str, Any]) -> bool:
        """Give back one lease taken with `acquire_one` (named as there) before the job ends, so the next job can take it. The
        others stay held. Returns False when this job does not hold it."""
        if item["resource"] in self.pinned:
            return False  # requested for the whole job (`--lease`): the stage does not give it back
        actual = self.taken.pop(item["resource"], None)
        if actual is None or self.keeper is None:
            return False
        released = self.keeper.release_one(actual)
        if released is None:
            return False
        self.events.emit("lease.released", actual, data={"resource": actual, "ok": bool(released)})
        return bool(released)

    def probe_lease(self, resource: str) -> str | None:
        """Why `resource` cannot be taken right now (a live holder other than this job), or None. Takes nothing."""
        status = self.leases.status(resource)
        if status.state != "held" or status.record is None:
            return None
        return None if status.record.session == self.job_id else f"{resource} is {status.record.describe()}"

    def lost_leases(self) -> list[str]:
        return list(self.keeper.lost) if self.keeper is not None else []

    def release_leases(self) -> None:
        if self.keeper is None:
            return
        self.keeper.stop()
        held = self.keeper.held()
        failed = self.keeper.release_all()
        for resource in held:
            self.events.emit("lease.released", resource, data={"resource": resource, "ok": resource not in failed})
        if self.keeper.lost:
            self.events.emit("log", "a lease was lost while the job ran: " + ", ".join(self.keeper.lost))

    def execute(self) -> None:
        payload = self.spec["payload"]
        watchdog = self.spec["watchdog"]
        if payload["type"] == "command":
            options = dict(
                progress_files=tuple(Path(p) for p in watchdog.get("progressFiles", [])),
                heartbeat=Path(watchdog["heartbeat"]) if watchdog.get("heartbeat") else None,
                log_counts=watchdog.get("logCounts"), cpu_counts=bool(watchdog.get("cpuCounts")),
                poll_sec=float(watchdog.get("pollSec", 0.25)), tick_sec=float(watchdog.get("tickSec", 15.0)),
                cancel_file=self.store.cancel)
            self.events.emit("step.started", " ".join(payload["argv"])[:300], step="command")
            outcome = supervise.supervise(
                payload["argv"], supervise.Watchdog(self.timeout_sec, self.stall_sec, **options), self.store.console,
                payload.get("cwd"), self.command_environment(), self.on_supervise_event, bool(self.spec.get("contractExitCodes")))
            self.events.emit("step.finished", outcome.reason, step="command", status=outcome.status,
                             data={"returncode": outcome.returncode, "elapsedSec": round(outcome.elapsed_sec, 3)})
            if outcome.cancelled:
                self.state, self.status, self.reason = "cancelled", None, outcome.reason
            else:
                self.status, self.reason = outcome.status, outcome.reason
            return
        if payload["type"] == "pipeline":
            from . import pipeline
            if self.spec.get("offload") and self.run_elsewhere():
                return
            context = JobContext(
                self.store, self.events, self.spec, self.job_id, self.flush, lambda: self.store.cancel.exists(),
                RunLayout(Path(self.spec["artifactsRoot"]), self.spec["project"], self.spec["sha8"], self.job_id), self.acquire_one,
                self.home, work=self.work_dirs(), lost_leases=self.lost_leases, release=self.release_one, probe=self.probe_lease,
                set_phase=self.set_phase, wait_clock=self.waiting)
            with _PipelineWatch(self) as guard:
                outcome = pipeline.run_pipeline_job(context)
            if guard.timed_out:
                self.status, self.reason = constants.TIMEOUT, f"the pipeline did not finish within the {self.timeout_sec:g} s timeout"
                self._mark_result_timeout()
            elif outcome.cancelled:
                self.state, self.status, self.reason = "cancelled", None, "cancelled by request"
            else:
                self.status, self.reason = outcome.status, outcome.reason
            return
        raise JobError(f"unknown payload type {payload['type']!r}")

    def run_elsewhere(self) -> bool:
        """Offloading (`offload.py`): when every local Editor slot is busy and another host can take the run, it runs there and this job
        follows it: the remote events are copied into this job and the remote result becomes its result. False: run it here (the usual
        case, and the answer after any failure before the remote run started)."""
        from . import commands, offload

        spec = self.spec["offload"]
        try:
            runner = offload.Offloader(
                offload.Placement.from_spec(spec), emit=self.events.emit, cancelled=lambda: self.store.cancel.exists(), directory=self.store.directory,
                forward=lambda entry, target, prepared, reason: commands.offload_forward(spec, entry, target, prepared, reason), home=self.home)
            outcome = runner.run()
        except Exception as error:  # noqa: BLE001 - a failure of the offer itself must leave the run where it was: in the local queue
            self.events.emit("log", f"offloading is off for this run: {type(error).__name__}: {error}")
            return False
        if outcome is None:
            return False
        if outcome.rerun:
            return False
        if outcome.cancelled or self.store.cancel.exists():
            self.state, self.status, self.reason = "cancelled", None, outcome.reason or "cancelled by request"
        else:
            self.status, self.reason = outcome.status, outcome.reason
        return True

    def work_roots(self) -> workroot.WorkRoots | None:
        return workroot.WorkRoots(Path(self.spec["workRoot"])) if self.spec.get("workRoot") else None

    def work_dirs(self) -> workroot.JobDirs | None:
        roots = self.work_roots()
        return roots.job(self.job_id) if roots else None

    def _mark_result_timeout(self) -> None:
        """The timeout raised the cancel request, so the stage wrote BLOCKED; the result must say what really ended the run."""
        try:
            document = core.read_json(self.store.result)
        except (OSError, ValueError):
            return
        if document.get("status") in (constants.BLOCKED, constants.PASS):
            document["status"], document["reason"] = constants.TIMEOUT, self.reason
            core.atomic_write_json(self.store.result, document)

    def finish(self) -> None:
        if self.state == "running":
            self.state = "finished"
        self.last_progress = core.utc_now()
        self.events.emit("job.finished", self.reason, status=self.status or "BLOCKED", data={"state": self.state})
        self.flush(force=True)

    def cleanup_outputs(self) -> None:
        """Remove the outputs the job declared; record what was removed, kept and refused in job.json, result.json and an event."""
        try:
            record = clean_declared_outputs(self.spec, self.job_id, self.home, self.probe_lease)
        except Exception as error:  # noqa: BLE001 - the job must still end; the failure is recorded, not hidden
            base, paths = _declared(self.spec)
            record = None if base is None else {
                "base": str(base), "removed": [], "refused": [],
                "kept": [{"path": item, "reason": f"output cleanup failed: {type(error).__name__}: {error}"} for item in paths]}
            if record is None:
                self.events.emit("log", f"output cleanup failed: {type(error).__name__}: {error}")
        if record is None:
            return
        self.output_cleanup = record
        self.events.emit("log", "output cleanup: " + _cleanup_summary(record), data={"cleanup": record})
        _record_in_result(self.store.result, record)
        self.flush(force=True)

    def cleanup(self) -> None:
        self.cleanup_outputs()
        if not self.spec.get("cleanup", True):
            return
        layout = RunLayout(Path(self.spec["artifactsRoot"]), self.spec["project"], self.spec["sha8"], self.job_id)
        import tempfile
        payload = self.spec["payload"]
        roots = [tempfile.gettempdir(), *self.spec.get("tempRoots", [])]
        if self.spec.get("workRoot"):
            roots.append(str(workroot.WorkRoots(Path(self.spec["workRoot"])).jobs))
        if payload.get("projectDir"):
            roots.append(payload["projectDir"])
        self.cleanup_work()
        report = artifacts.cleanup_run(layout, [Path(p) for p in self.spec.get("protectedPaths", [])], status=self.status,
                                       allowed_roots=roots)
        if report.removed or report.kept or report.skipped_reason:
            self.events.emit("log", "cleanup", data={"removed": list(report.removed), "kept": [list(item) for item in report.kept],
                                                      "skipped": report.skipped_reason})
            self.flush(force=True)
        self.collect_old_runs(layout)

    def collect_old_runs(self, layout: RunLayout) -> None:
        """Remove the run folders older than `retention.keepDays` (and the oldest beyond `retention.maxGiB`) when a job ends, at most
        once an hour per artifacts root, so nobody has to start `valtrion gc`. This job's own folder is never touched. A failure here
        never changes the job's outcome."""
        from . import config
        try:
            settings = config.load_host_settings(self.home)
            limit = settings.retention_max_gib
            report = artifacts.gc_if_due(Path(self.spec["artifactsRoot"]), settings.retention_days,
                                         None if limit is None else int(limit * 1024 ** 3), [layout.directory])
        except Exception as error:  # noqa: BLE001 - housekeeping must not fail a finished job
            self.events.emit("log", f"old run cleanup failed: {type(error).__name__}: {error}")
            return
        if report is not None and report.removed:
            self.events.emit("log", f"old run cleanup: {len(report.removed)} run folder(s) removed", data={"removed": list(report.removed)})
            self.flush(force=True)


    def cleanup_work(self) -> None:
        """Remove everything the job created under the work root (checkout, builds, exports, DerivedData, temp). Results and logs
        are in the run folder under the artifacts root, saved before this point, so a failed job is cleaned too."""
        roots = self.work_roots()
        if roots is None:
            return
        kept = work_cleanup_blocker(self.spec)
        if kept:
            self.events.emit("log", f"work directories kept: {kept}", data={"kept": str(roots.job(self.job_id).base)})
            return
        problem = save_adapter_logs(self.spec)
        if problem:
            self.events.emit("log", problem)
        try:  # the tree is complete here (Library, package cache, build output): the one place the real longest path is known
            for warning in workroot.checkout_warnings(roots.job(self.job_id).checkout):
                self.events.emit("log", warning, data={"warning": "path-length"})
        except OSError:
            pass
        try:
            removed = workroot.cleanup_job(roots, self.job_id, inbox=self.spec["payload"].get("inbox"))
        except (OSError, workroot.WorkRootError) as error:
            self.events.emit("log", f"work cleanup failed: {error}")
            return
        if removed:
            self.events.emit("log", "work cleanup", data={"removed": removed})
            self.flush(force=True)


def _cleanup_summary(record: Mapping[str, Any]) -> str:
    return f"{len(record['removed'])} removed, {len(record['kept'])} kept, {len(record['refused'])} refused"


def _record_in_result(path: Path, record: Mapping[str, Any]) -> None:
    """Add the output cleanup to a saved result.json (a pipeline job's); a result that would no longer validate is left as it is."""
    try:
        document = core.read_json(path)
    except (OSError, ValueError):
        return
    if not isinstance(document, dict) or document.get("schema") != "gdv.result/1":
        return
    from .schema import Validator
    updated = {**document, "cleanup": dict(record)}
    if Validator().validate(updated, "gdv.result/1"):
        return
    core.atomic_write_json(path, updated)


class _PipelineWatch:
    """Liveness and the hard timeout of a pipeline job. A pipeline is not a supervised process, so a thread pulses a `progress`
    event (this is what a watcher judges the job's age by, through a long silent build or lease wait) and enforces `timeoutSec`
    by raising the cancel request, which every stage and the device poll honour."""

    def __init__(self, runner: "_Runner") -> None:
        self._runner = runner
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="valtrion-pipeline-watch", daemon=True)
        self.timed_out = False

    def __enter__(self) -> "_PipelineWatch":
        self._thread.start()
        return self

    def __exit__(self, *_: object) -> None:
        self._stop.set()
        self._thread.join(timeout=5)

    def _run(self) -> None:
        runner = self._runner
        tick = float(runner.spec["watchdog"].get("tickSec", 15.0))
        started = next_pulse = time.monotonic()
        already_waited = runner.lease_wait_elapsed()  # leases of the job spec were taken before the watch started: not in `now - started`
        while not self._stop.wait(0.25):
            now = time.monotonic()
            working = now - started - (runner.lease_wait_elapsed() - already_waited)
            if working >= runner.timeout_sec and not self.timed_out:
                self.timed_out = True
                runner.events.emit("timeout.detected", f"no result within the {runner.timeout_sec:g} s timeout")
                try:
                    runner.store.cancel.write_text("timeout\n", encoding="utf-8")
                except OSError:
                    pass
            if now >= next_pulse:
                next_pulse = now + tick
                runner.last_progress = core.utc_now()
                data = {"elapsedSec": round(now - started, 1), "workingSec": round(working, 1), "currentPhase": runner.phase,
                        "buildLogBytes": runner.build_log_bytes()}
                runner.events.emit("progress", "pipeline running", data=data)
                runner.flush(force=True)


def preload_runtime() -> None:
    """Import every module of the package and read every contract schema now. The runner executes from a staged copy of the CLI that
    lives outside the repository and that something may remove while a long job runs; a module imported or a schema read lazily
    after that point would fail the job after its work was done (#18). Nothing here may raise: a module that cannot be imported
    on this platform is left for whoever needs it."""
    import importlib
    import pkgutil
    package = sys.modules[__package__ or "valtrion"]
    for module in pkgutil.walk_packages(package.__path__, package.__name__ + "."):
        if module.name.endswith(".__main__"):
            continue  # importing it runs the CLI
        if module.name.startswith(package.__name__ + ".providers."):
            continue  # adapters register themselves when imported; `load_known` below imports the ones nobody registered
        try:
            importlib.import_module(module.name)
        except Exception:  # noqa: BLE001 - e.g. a provider of another platform
            continue
    from . import providers, schema
    providers.load_known()
    schema.Validator().preload()


def run_job(directory: Path, home: Path | None = None, leases: lease.LeaseManager | None = None) -> int:
    """Entry of the detached runner. Always leaves job.json in a final state and releases every lease it took."""
    preload_runtime()
    runner = _Runner(directory, home, leases)
    agent = runner.spec.get("launchd")
    os.environ[core.JOB_DOMAIN_ENV] = (agent.get("domain") or "launchd") if isinstance(agent, dict) else ""  # read by the iOS signing check
    _install_cancel_signals(runner.store.cancel)
    core.atomic_write_json(directory / "runner.json", {"pid": os.getpid(), "token": core.process_start_token(os.getpid())})
    runner.events.emit("job.started", f"pid {os.getpid()} on {runner.spec['host']['id']}",
                       data={"host": runner.spec["host"], "kind": runner.spec["kind"]})
    runner.flush(force=True)
    try:
        blocked = runner.acquire_leases()
        if blocked:
            runner.status, runner.reason = constants.BLOCKED, blocked[len("BLOCKED: "):]
        else:
            runner.execute()
    except BaseException as error:  # noqa: BLE001 - the job must always reach a final state
        runner.status, runner.reason = constants.FAIL, f"runner error: {type(error).__name__}: {error}"
        runner.events.emit("log", runner.reason)
    finally:
        try:
            runner.release_leases()
            # Before the final state, so a watcher that stops at `finished` has seen every event, cleanup included.
            runner.cleanup()
        except BaseException as error:  # noqa: BLE001 - cleanup must never stop the job from reaching its final state
            runner.events.emit("log", f"cleanup failed: {type(error).__name__}: {error}")
        finally:
            runner.finish()
    _remove_launchd_agent(runner.spec)
    return constants.exit_code_for_status(runner.status) if runner.status else constants.EXIT_BLOCKED


def _install_cancel_signals(cancel_file: Path) -> None:
    def request_cancel(*_: object) -> None:
        try:
            cancel_file.write_text("signal\n", encoding="utf-8")
        except OSError:
            pass

    for name in ("SIGTERM", "SIGBREAK", "SIGHUP"):
        number = getattr(signal, name, None)
        if number is not None:
            try:
                signal.signal(number, request_cancel)
            except (ValueError, OSError):
                pass


def _remove_launchd_agent(spec: Mapping[str, Any]) -> None:
    agent = spec.get("launchd")
    if not agent:
        return
    uid = os.getuid() if hasattr(os, "getuid") else 0
    _retire_launchd_files(agent.get("files") or [], spec)
    targets = [agent["domain"]] if agent.get("domain") else [f"user/{uid}", f"gui/{uid}"]
    for target in targets:
        # Fire and forget: bootout signals the very process that calls it and waits for it to exit, so it must not be awaited here.
        subprocess.Popen(["launchctl", "bootout", f"{target}/{agent['label']}"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True)


def _retire_launchd_files(files: Sequence[str], spec: Mapping[str, Any]) -> None:
    """Keep the runner's log with the run (it is a diagnostic), then remove the job definition and log from the work root."""
    if not files:
        return
    plist, log = Path(files[0]), Path(files[1])
    try:
        run_folder = RunLayout(Path(spec["artifactsRoot"]), spec["project"], spec["sha8"], spec["jobId"]).directory
        if log.is_file():
            shutil.copyfile(log, run_folder / "runner.log")
    except (OSError, KeyError):
        pass
    for item in (plist, log):
        try:
            item.unlink()
        except OSError:
            pass


# -- starting ---------------------------------------------------------------------------------------------------------------


@dataclass
class JobRequest:
    kind: str
    project: str
    sha: str | None
    label: str
    payload: dict
    host: dict  # {id, transport, selectedBy}
    stall_sec: float = supervise.DEFAULT_STALL_SEC
    timeout_sec: float = 3600
    progress_files: tuple[str, ...] = ()
    heartbeat: str | None = None
    log_counts: bool | None = None
    cpu_counts: bool = False
    poll_sec: float = 0.25
    tick_sec: float = 15.0
    contract_exit_codes: bool = False
    leases: tuple[dict, ...] = ()
    lease_wait_sec: float = 0
    lease_ttl_sec: int = DEFAULT_LEASE_TTL_SEC
    owner: str = ""
    purpose: str = ""
    cleanup: bool = True
    protected_paths: tuple[str, ...] = ()
    #: Seconds a build waits for free disk space (`--disk-wait`); None leaves it to `disk.waitSec` of host.json.
    disk_wait_sec: float | None = None
    #: Output paths (relative to `cleanup_base`, checked with `outputs.declare`) that the job removes when it ends.
    cleanup_paths: tuple[str, ...] = ()
    cleanup_base: str | None = None
    extra: dict = field(default_factory=dict)


def create_job(request: JobRequest, artifacts_root: Path, home: Path | None = None,
               work_roots: workroot.WorkRoots | None = None) -> tuple[RunLayout, dict]:
    """Create the run folder with spec.json and a queued job.json, and index the job id. Nothing is started yet. With
    `work_roots` the job also gets its directories under the work root and the `GDV_*` variables that name them."""
    if request.kind not in JOB_KINDS:
        raise JobError(f"unknown job kind {request.kind!r}")
    if request.stall_sec <= 0 or request.timeout_sec <= 0:
        raise JobError("stall and timeout windows must be positive; they cannot be disabled")
    sha8 = artifacts.sha8_of(request.sha)
    base = new_job_id(request.label, sha8)
    job_id, counter = base, 1
    while True:
        layout = RunLayout(artifacts_root, request.project, sha8, job_id)
        layout.directory.parent.mkdir(parents=True, exist_ok=True)
        try:
            layout.directory.mkdir()  # atomic: two starts in the same second cannot both own one folder
            break
        except FileExistsError:
            counter += 1
            job_id = f"{base}-{counter}"
    spec = {
        "jobId": job_id, "kind": request.kind, "project": layout.relative.parts[0], "sha8": sha8, "sha": request.sha,
        "artifactsRoot": str(artifacts_root), "host": request.host, "payload": request.payload,
        "watchdog": {"stallSec": request.stall_sec, "timeoutSec": request.timeout_sec, "progressFiles": list(request.progress_files),
                     "heartbeat": request.heartbeat, "logCounts": request.log_counts, "cpuCounts": request.cpu_counts,
                     "pollSec": request.poll_sec, "tickSec": request.tick_sec},
        "contractExitCodes": request.contract_exit_codes, "leases": list(request.leases), "leaseWaitSec": request.lease_wait_sec,
        "leaseTtlSec": request.lease_ttl_sec, "owner": request.owner, "purpose": request.purpose, "cleanup": request.cleanup,
        "protectedPaths": list(request.protected_paths), **request.extra}
    if request.disk_wait_sec is not None:
        spec["diskWaitSec"] = request.disk_wait_sec
    if request.cleanup_paths:
        spec["cleanupPaths"] = {"base": request.cleanup_base, "paths": list(request.cleanup_paths)}
    if work_roots is not None:
        dirs = work_roots.job(job_id)
        dirs.create()
        spec["workRoot"] = str(work_roots.root)
        spec["jobEnv"] = dirs.environment(work_roots, layout.directory)
    core.atomic_write_json(layout.spec, spec)
    stamp = core.utc_now()
    command = request.payload["argv"] if request.payload["type"] == "command" else ["pipeline", str(request.payload["file"])]
    core.atomic_write_json(layout.job_json, job_document(
        job_id, request.kind, "queued", None, None, stamp, stamp, request.host["id"], command, request.stall_sec, request.timeout_sec,
        stamp, 0))
    core.atomic_write_json(index_path(job_id, home), {"dir": str(layout.directory)})
    return layout, spec


def runner_argv(directory: Path, cli_root: Path | None = None, python: str | None = None) -> list[str]:
    if cli_root is None:
        return remote.local_cli_argv(["job", "_run", str(directory)])
    return [python or sys.executable, "-I", "-c", remote.LAUNCHER, str(cli_root), "job", "_run", str(directory)]


def stable_python(os_name: str, protected: Callable[..., str | None] = workroot.protected_location) -> str:
    """The interpreter a background job runs: the one that runs this CLI (the pipx or venv interpreter it was installed with, so
    the Python version is the one `valtrion` requires, never the system one). On macOS it must not lie in a folder the operating
    system protects: a background job there would be asked for folder access that nobody can answer."""
    if os_name == "macos":
        for path in (Path(sys.executable), Path(sys.prefix)):
            reason = protected(path, os_name)
            if reason:
                raise JobError(f"the interpreter {sys.executable} lies {reason}; install valtrion with pipx or `python tools/install.py` "
                               "into a folder outside Documents, Desktop, Downloads and cloud storage")
    return sys.executable


_CREATE_BREAKAWAY_FROM_JOB = 0x01000000
_CREATE_NO_WINDOW = 0x08000000  # not DETACHED_PROCESS: the venv launcher python.exe starts the real interpreter, which would open a console window
_CREATE_NEW_PROCESS_GROUP = 0x00000200


def launch_detached(
        directory: Path, os_name: str | None = None, domain: str = "auto", spec: dict | None = None,
        run_command: Callable[[Sequence[str]], "tuple[int, str]"] | None = None,
        work_roots: workroot.WorkRoots | None = None) -> dict:
    """Start the runner so that it outlives this process. Returns `{pid}` or `{launchd: {domain, label}}`. With `work_roots` a
    macOS background job runs the CLI staged under the work root, with the interpreter that runs this CLI and a working directory, plist
    and log there too, so that it reads nothing from a folder the operating system protects."""
    os_name = os_name or core.local_os()
    if os_name == "macos" and work_roots is not None:
        argv = runner_argv(directory, workroot.stage_runtime(work_roots, remote.CLI_ROOT), stable_python(os_name))
    else:
        argv = runner_argv(directory)
    log = directory / "runner.log"
    if os_name == "macos":
        return _launch_launchd(argv, directory, log, domain, spec, run_command, work_roots)
    with open(log, "ab") as handle:
        if os_name == "windows":
            base = _CREATE_NO_WINDOW | _CREATE_NEW_PROCESS_GROUP
            try:
                process = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=handle, stderr=subprocess.STDOUT, cwd=directory,
                                           creationflags=base | _CREATE_BREAKAWAY_FROM_JOB, close_fds=True)
            except OSError:  # the parent's Job Object does not allow breakaway
                process = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=handle, stderr=subprocess.STDOUT, cwd=directory,
                                           creationflags=base, close_fds=True)
        else:
            process = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=handle, stderr=subprocess.STDOUT, cwd=directory,
                                       start_new_session=True, close_fds=True)
    _DETACHED.append(process)  # referenced so a runner that outlives its handle does not raise a ResourceWarning at collection
    return {"pid": process.pid}


_DETACHED: list[subprocess.Popen] = []


def launchd_plist(argv: Sequence[str], directory: Path, log: Path, label: str, environ: Mapping[str, str] | None = None) -> bytes:
    environment = {"PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"}
    for name in (core.HOME_ENV,):
        if environ and environ.get(name):
            environment[name] = environ[name]
    return plistlib.dumps({
        "Label": label, "ProgramArguments": list(argv), "WorkingDirectory": str(directory), "RunAtLoad": True,
        # Without it launchd runs the agent, and every Unity, xcodebuild and clang it starts, at utility priority, which is
        # slower than the same command in a terminal (about 1.8x on a CPU-bound compile). The owner is waiting for these jobs.
        "ProcessType": "Interactive",
        "StandardOutPath": str(log), "StandardErrorPath": str(log), "EnvironmentVariables": environment})


def _launch_launchd(argv, directory, log, domain, spec, run_command, work_roots=None) -> dict:
    if domain not in ("auto", "user", "gui"):
        raise JobError(f"unknown launchd domain {domain!r}; use auto, user or gui")
    run = run_command or (lambda command: _run(command))
    uid = os.getuid() if hasattr(os, "getuid") else 0
    label = workroot.LAUNCHD_LABEL_PREFIX + core.safe_segment(directory.name, "job", 80)
    plist = directory / "launchd.plist"
    working = directory
    files: list[str] = []
    if work_roots is not None:
        # Everything launchd touches for this job lives under the work root; the run folder is only written by the runner itself.
        work_roots.launchd.mkdir(parents=True, exist_ok=True)
        plist, log, working = work_roots.launchd / f"{label}.plist", work_roots.launchd / f"{label}.log", work_roots.launchd
        files = [str(plist), str(log)]
    plist.write_bytes(launchd_plist(argv, working, log, label, os.environ))
    # `auto` prefers the user domain, which an SSH session without a login may not have, and falls back to the GUI domain.
    if spec is not None:
        # Before bootstrapping: the agent starts at load and reads spec.json at once, and its cleanup needs the label.
        spec["launchd"] = {"label": label, **({"files": files} if files else {})}
        core.atomic_write_json(directory / "spec.json", spec)
    failures = []
    for candidate in (("user", "gui") if domain == "auto" else (domain,)):
        target = f"{candidate}/{uid}"
        code, output = run(["launchctl", "bootstrap", target, str(plist)])
        if code == 0:
            break
        failures.append(f"launchctl bootstrap {target} failed: {output[:200]}")
    else:
        hint = "; the gui domain needs a logged-in user (owner action)" if domain in ("auto", "gui") else ""
        raise JobError("; ".join(failures) + hint)
    if spec is not None:
        spec["launchd"] = {"domain": target, "label": label, **({"files": files} if files else {})}
        core.atomic_write_json(directory / "spec.json", spec)
    return {"launchd": {"domain": target, "label": label}}


def _run(command: Sequence[str]) -> tuple[int, str]:
    done = boundedrun.run(list(command), capture_output=True, text=True, timeout=60, check=False, **nowindow.OPTIONS)
    return done.returncode, (done.stdout + done.stderr).strip()


def wait_started(directory: Path, timeout_sec: float = STARTUP_WAIT_SEC, sleep: Callable[[float], None] = time.sleep) -> bool:
    deadline = time.monotonic() + timeout_sec
    store = JobStore(directory)
    while time.monotonic() < deadline:
        if store.events.exists():
            return True
        sleep(0.1)
    return False


def _mentions_android(request: JobRequest) -> bool:
    """Whether the job's command names Android (a `-buildTarget Android`, an `android` build script): a heuristic for the warning only."""
    argv = request.payload.get("argv") or []
    return any("android" in str(item).lower() for item in argv)


def start_job(request: JobRequest, artifacts_root: Path, home: Path | None = None, os_name: str | None = None, domain: str = "auto",
              foreground: bool = False, wait_sec: float = STARTUP_WAIT_SEC, work_roots: workroot.WorkRoots | None = None) -> dict:
    """Create and start a job; returns as soon as the runner is up. Foreground runs the job in this process (tests, debugging)."""
    layout, spec = create_job(request, artifacts_root, home, work_roots)
    info = {"jobId": spec["jobId"], "dir": str(layout.directory), "relDir": layout.relative.as_posix(), "host": request.host["id"]}
    if work_roots is not None:
        warnings = workroot.start_warnings(work_roots.root, spec["jobId"], os_name, _mentions_android(request))  # the same text `valtrion doctor` gives
        if warnings:
            info["warnings"] = warnings
    if foreground:
        info["exitCode"] = run_job(layout.directory, home)
        return info
    if os_name == "macos" or (os_name is None and core.local_os() == "macos"):
        launched = launch_detached(layout.directory, "macos", domain, spec, work_roots=work_roots)
    else:
        launched = launch_detached(layout.directory, os_name)
    info.update(launched)
    if not wait_started(layout.directory, wait_sec):
        raise JobError(f"the runner of {spec['jobId']} did not start within {wait_sec:g} s (see {layout.directory / 'runner.log'}, or the .log named after the job label in the work root's launchd folder)")
    return info


# -- cancel -----------------------------------------------------------------------------------------------------------------


def cancel_job(directory: Path, grace_sec: float = 15.0, sleep: Callable[[float], None] = time.sleep) -> dict:
    """Ask the runner to stop (it kills the step's tree and releases its leases). A runner that ignores the request for
    `grace_sec`, or one that is already dead, is dealt with directly. Idempotent."""
    store = JobStore(directory)
    job = store.read_job()
    if job["state"] in ("finished", "cancelled"):
        return {"jobId": job["jobId"], "state": job["state"], "note": "already ended"}
    store.cancel.write_text(f"requested {core.utc_now()}\n", encoding="utf-8")
    pid = job.get("pid") if _runner_is_ours(store, job.get("pid")) is not False else None
    deadline = time.monotonic() + grace_sec
    while time.monotonic() < deadline:
        if store.read_job()["state"] in ("finished", "cancelled"):
            return {"jobId": job["jobId"], "state": store.read_job()["state"], "note": "stopped by the runner"}
        if not pid or not core.process_alive(pid):
            break
        sleep(0.25)
    forced = False
    if pid and core.process_alive(pid):
        ours = _runner_is_ours(store, pid)
        if ours:
            forced = supervise.kill_process_tree(pid)
        elif ours is None and (state := store.read_job()["state"]) not in ("finished", "cancelled"):
            return {"jobId": job["jobId"], "state": state,
                    "note": "asked to stop, but its process could not be checked, so nothing was forced or released; cancel it again"}
    final = store.read_job()
    if final["state"] not in ("finished", "cancelled"):
        # The runner is gone and left the job open; close it so no watcher waits for it, and free what it held. What it registered
        # as temporary is removed only when the runner is certainly dead: killed just now, or its recorded pid is no longer alive.
        # A live process that cannot be shown to be the runner (no runner record, a reused pid) may still be working there.
        recorded = job.get("pid")
        _close_orphaned(store, final, remove_temporaries=forced or not recorded or not core.process_alive(recorded))
    return {"jobId": job["jobId"], "state": "cancelled", "note": "runner was killed" if forced else "runner was already gone"}


def _remove_orphaned_temporaries(spec: Mapping[str, Any], job_id: str, events: "EventLog", directory: Path) -> None:
    """A runner that died (killed, crashed, cancelled by force) never ran its cleanup, so what its build registered as temporary
    (an iOS export folder inside the project, the build output) stayed, and the next build on the same tree found the export
    folder in its way and was BLOCKED. Remove those paths now, with the rules of the runner's own cleanup (only inside the run
    folder, the temp folders, the work root jobs folder and the project; nothing protected or retained). No result will be saved
    by a dead runner, so it is not waited for."""
    if not spec.get("cleanup", True):
        return
    import tempfile
    try:
        layout = RunLayout(Path(spec["artifactsRoot"]), spec["project"], spec["sha8"], job_id)
        if layout.directory.resolve() != directory.resolve():
            events.emit("log", f"the spec of {job_id} does not describe the folder it lies in: its temporary paths are left")
            return
        roots = [tempfile.gettempdir(), *spec.get("tempRoots", [])]
        if spec.get("workRoot"):
            roots.append(str(workroot.WorkRoots(Path(spec["workRoot"])).jobs))
        if spec["payload"].get("projectDir"):
            roots.append(spec["payload"]["projectDir"])
        report = artifacts.cleanup_run(layout, [Path(p) for p in spec.get("protectedPaths", [])], allowed_roots=roots, require_result=False)
    except (OSError, KeyError, ValueError) as error:
        events.emit("log", f"temporary paths of the dead runner could not be removed: {error}")
        return
    if report.removed or report.kept:
        events.emit("log", "cleanup of a dead runner's temporary paths",
                    data={"removed": list(report.removed), "kept": [list(item) for item in report.kept]})


def reap_cancelled_jobs(artifacts_root: Path, project: str, project_dir: Path, events: "EventLog", current_job: str) -> int:
    """Before a build: remove the temporary paths that jobs of the same project tree left when they were cancelled by a version that
    did not clean up (or whose cleanup failed), so a leftover export folder in the project does not block this build. The caller
    holds the project's lease, so nobody else builds in `project_dir`. Only a job whose state is `cancelled`, whose project folder
    is `project_dir` and whose registry still lists paths is touched; the same rules as `_remove_orphaned_temporaries`."""
    base = artifacts_root / core.safe_segment(project, "project")
    reaped = 0
    if not base.is_dir():
        return reaped
    wanted = project_dir.resolve()
    for job_json in sorted(base.glob("*/*/job.json")):
        directory = job_json.parent
        registry = directory / artifacts.TEMP_REGISTRY
        try:
            if directory.name == current_job or registry.stat().st_size <= 2:  # absent, or an emptied `[]`
                continue
            document = core.read_json(job_json, attempts=2)
            if document.get("state") != "cancelled":
                continue
            if document.get("pid") and core.process_alive(int(document["pid"])):
                continue  # a live process under the recorded pid may still be the runner (cancel could not prove otherwise)
            if not core.read_json(registry, attempts=2):
                continue
            spec = core.read_json(directory / "spec.json", attempts=2)
            if Path(spec["payload"]["projectDir"]).resolve() != wanted:
                continue
        except (OSError, ValueError, AttributeError, KeyError, TypeError):
            continue
        _remove_orphaned_temporaries(spec, directory.name, events, directory)
        reaped += 1
    return reaped


def _runner_is_ours(store: JobStore, pid: int | None) -> bool | None:
    """Whether `pid` is still the runner of this job and not an unrelated process that reused the number. The runner records its
    start time; a process is stopped only when that matches, so a dead runner's pid is never used against someone else's process.
    None when a start time cannot be read (`ps` gave no answer): the process is then neither stopped nor taken for gone. A runner
    that could not record its own start time counts so only while it still updates its job."""
    if not pid or not core.process_alive(pid):
        return False
    try:
        recorded = core.read_json(store.directory / "runner.json")
    except (OSError, ValueError):
        return False
    if recorded.get("pid") != pid:
        return False
    if recorded.get("token") is None:
        try:
            age = (core.now() - core.parse_utc(store.read_job()["updatedUtc"])).total_seconds()
        except (OSError, ValueError, KeyError):
            return False
        return None if age < STARTUP_GRACE_SEC else False
    current = core.process_start_token(pid)
    return None if current is None else recorded["token"] == current


def _close_orphaned(store: JobStore, job: dict, remove_temporaries: bool = True) -> None:
    spec = store.read_spec()
    events = EventLog(store, job["jobId"])
    manager = lease.LeaseManager(host_id=spec["host"]["id"])
    for item in manager.list_all():
        if item.record and item.record.session == job["jobId"]:
            manager.release(item.resource, job["jobId"], item.record.pid)
            events.emit("lease.released", item.resource, data={"resource": item.resource, "ok": True})
    record = None
    if remove_temporaries:
        _remove_orphaned_temporaries(spec, job["jobId"], events, store.directory)
        try:
            record = clean_declared_outputs(spec, job["jobId"])
        except Exception as error:  # noqa: BLE001 - closing the job must not fail on it
            events.emit("log", f"output cleanup failed: {type(error).__name__}: {error}")
        if record is not None:
            events.emit("log", "output cleanup: " + _cleanup_summary(record), data={"cleanup": record})
            _record_in_result(store.result, record)
    else:
        events.emit("log", "the process of the job's pid is alive but not shown to be its runner: its temporary paths are left")
    if spec.get("workRoot"):
        kept = work_cleanup_blocker(spec)
        if kept:
            events.emit("log", f"work directories kept: {kept}")
        else:
            problem = save_adapter_logs(spec)
            if problem:
                events.emit("log", problem)
            try:
                workroot.cleanup_job(workroot.WorkRoots(Path(spec["workRoot"])), job["jobId"], inbox=spec["payload"].get("inbox"))
            except (OSError, workroot.WorkRootError) as error:
                events.emit("log", f"work cleanup failed: {error}")
    _remove_launchd_agent(spec)  # the dead runner never got to retire its own definition and log
    events.emit("job.finished", "cancelled; the runner was gone", status=constants.BLOCKED, data={"state": "cancelled"})
    job = dict(job)
    job.update({"state": "cancelled", "status": None, "reason": "cancelled by request", "updatedUtc": core.utc_now(), "eventsOffset": events.offset})
    if record is not None:
        job["cleanup"] = record
    core.atomic_write_json(store.job_json, job)


# -- watching ---------------------------------------------------------------------------------------------------------------


@dataclass
class WatchOutcome:
    status: str
    reason: str | None
    offset: int
    state: str | None = None
    info: dict | None = None

    @property
    def exit_code(self) -> int:
        return constants.exit_code_for_status(self.status)


def watch(
        fetch: Callable[[int], "dict | None"], emit: Callable[[str], None], offset: int = 0, stall_sec: float | None = None,
        poll_sec: float = 2.0, unreachable_sec: float = 1800.0, sleep: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic) -> WatchOutcome:
    """Follow a job to its end. `fetch(offset)` returns a `tail_info` dict, or None when the host cannot be reached (a dropped
    connection); it raises JobError for a permanent problem. Stall is judged from the age of the last event on the host (with
    `ALIVE_RUNNER_GRACE_SEC` on top while the runner is alive, because the runner judges its own command), so an unreachable host
    never counts as a stall; a host unreachable for `unreachable_sec` is BLOCKED (the job keeps running and
    can be resumed from the returned offset)."""
    unreachable_since: float | None = None
    while True:
        try:
            info = fetch(offset)
        except JobError as error:
            return WatchOutcome(constants.BLOCKED, str(error), offset)
        if info is None:
            if unreachable_since is None:
                unreachable_since = monotonic()
            if monotonic() - unreachable_since >= unreachable_sec:
                return WatchOutcome(constants.BLOCKED, f"the host was unreachable for {unreachable_sec:g} s; the job keeps running, "
                                    f"resume with --from {offset}", offset)
            sleep(poll_sec)
            continue
        unreachable_since = None
        for line in info["lines"]:
            emit(line)
        offset = info["nextOffset"]
        if info["state"] == "finished":
            return WatchOutcome(info["status"] or constants.FAIL, info["reason"], offset, "finished", info)
        if info["state"] == "cancelled":
            return WatchOutcome(constants.BLOCKED, info["reason"] or "cancelled", offset, "cancelled", info)
        window = stall_sec if stall_sec is not None else float(info["stallSec"])
        alive = bool(info.get("runnerAlive"))  # absent from an older host: judged by the age of the last event alone, as before
        if info["ageSec"] >= window + (ALIVE_RUNNER_GRACE_SEC if alive else 0) and not info["lines"]:
            cause = "the runner is alive but silent" if alive else "the runner may be dead"
            return WatchOutcome(constants.STALL, f"no event for {info['ageSec']:.0f} s (stall window {window:g} s); {cause}",
                                offset, info["state"], info)
        sleep(poll_sec)
