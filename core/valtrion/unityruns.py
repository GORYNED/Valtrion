"""The `valtrion unity run`s of this host, so that other commands can say what a run does now and how the last ones ended.

A `unity run` has no job folder: it runs in the caller's terminal. Each run keeps one small file below `<home>/unity-runs`: the project, what it
runs, whether it waits (for what, since when), runs Unity or has ended, and its result. `job list`, `job status` and the dashboard read them.
The files of the last `KEEP` runs stay as the history. They only inform: a file that cannot be written never stops or changes a run.

`job cancel` stops a run through a second file next to it (`<id>.stop`), which the run looks for every second: the run itself then stops Unity
and gives its leases back, so no process is ever stopped by its id from outside."""
from __future__ import annotations

import os
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterable

from . import constants, core, testprogress

SCHEMA = "gdv.unityrun/1"
FOLDER = "unity-runs"
#: Files of ended runs that stay.
KEEP = 50
#: A run without a lease renews its file at least every `lease.WAIT_NOTICE_SEC` while it waits. When it has not for this long, its process id
#: belongs to another process.
SILENT_SEC = 180.0
#: How long `stop` waits for a run to end: Unity gets some seconds to end by itself before it is killed.
STOP_WAIT_SEC = 30.0
_ID = re.compile(r"unity-\d{8}-\d{6}-\d+(?:-\d+)?")
_LEASE_TIMES = re.compile(r" since \S+, renewed \S+, ttl \d+s")  # of `LeaseRecord.describe`: noise in a sentence for a reader


def folder(home: Path | None = None) -> Path:
    return (home or core.valtrion_home()) / FOLDER


def readable_holder(reason: str) -> str:
    """The reason of a wait without the time stamps of the lease that holds it up."""
    return _LEASE_TIMES.sub("", reason)


class RunError(Exception):
    """There is no such run."""


class Recorder:
    """Writes the file of one run. `end` keeps what is written first: a run has one result."""

    def __init__(self, home: Path | None, session: str, title: str, project: Path, log: Path | None = None,
                 now: Callable[[], datetime] = core.now) -> None:
        self._home = home
        self._now = now
        started = now()
        first = f"unity-{started.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}"
        self.id, number = first, 1
        while self._taken():  # two runs of one process within a second
            number += 1
            self.id = f"{first}-{number}"
        self.path = folder(home) / f"{self.id}.json"
        self.stop_path = self.path.with_suffix(".stop")
        self._document: dict[str, Any] = {
            "schema": SCHEMA, "id": self.id, "session": session, "pid": os.getpid(), "title": title, "project": str(project),
            "log": str(log) if log else None, "state": "starting", "startedUtc": core.format_utc(started), "unityStartedUtc": None,
            "waiting": None, "status": None, "reason": None, "tests": None, "endedUtc": None}
        self._write()

    def _taken(self) -> bool:
        try:
            return (folder(self._home) / f"{self.id}.json").exists()
        except OSError:
            return False

    def _write(self) -> None:
        self._document["updatedUtc"] = core.format_utc(self._now())
        try:
            core.atomic_write_json(self.path, self._document)
        except OSError:
            pass

    def waiting(self, resource: str, reason: str, waited_sec: float) -> None:
        self._document.update(state="waiting", waiting={
            "resource": resource, "holder": readable_holder(reason), "utc": core.format_utc(self._now()), "waitedSec": round(waited_sec, 1)})
        self._write()

    def went_on(self) -> None:
        """The wait is over; Unity has not started yet."""
        if self._document["state"] == "waiting":
            self._document.update(state="starting", waiting=None)
            self._write()

    def unity_started(self) -> None:
        self._document.update(state="running", waiting=None, unityStartedUtc=core.format_utc(self._now()))
        self._write()

    def releasing(self) -> None:
        """The leases are given back next: without them only a fresh file shows that the run is still there."""
        if self._document["state"] != "ended":
            self._write()

    def stop_requested(self) -> bool:
        try:
            return self.stop_path.exists()
        except OSError:
            return False

    def end(self, status: str, reason: str | None, tests: dict | None = None) -> None:
        """`tests`: the last progress the Unity package reported (`testprogress.read`)."""
        if self._document["state"] == "ended":
            return
        kept = {key: tests[key] for key in ("total", "done", "passed", "failed", "skipped", "current")} if tests else None
        self._document.update(state="ended", waiting=None, status=status, reason=reason, tests=kept, endedUtc=core.format_utc(self._now()))
        self._write()
        try:
            self.stop_path.unlink(missing_ok=True)
        except OSError:
            pass
        prune(self._home)


def _files(home: Path | None) -> list[Path]:
    """Newest first: the name starts with the time of the start."""
    try:
        return sorted(folder(home).glob("*.json"), key=lambda path: path.name, reverse=True)
    except OSError:
        return []


def _read(path: Path) -> dict | None:
    try:
        document = core.read_json(path, attempts=3)
    except (OSError, ValueError):
        return None
    return document if isinstance(document, dict) and document.get("schema") == SCHEMA else None


def prune(home: Path | None = None, keep: int = KEEP) -> None:
    """Remove the oldest files beyond `keep`; never the file of a run whose process may still be there."""
    for path in _files(home)[keep:]:
        document = _read(path)
        try:
            if document is None or document.get("state") == "ended" or not core.process_alive(int(document.get("pid") or 0)):
                path.unlink()
                path.with_suffix(".stop").unlink(missing_ok=True)
        except (OSError, TypeError, ValueError):
            continue


def _age(utc: Any, now: datetime) -> float | None:
    try:
        return max(0.0, round((now - core.parse_utc(utc)).total_seconds(), 1))
    except (TypeError, ValueError):
        return None


def _is_alive(document: dict, now: datetime, holders: set[str]) -> bool:
    """The process is there and it is this run: it holds a lease, or it wrote its file a moment ago (a process id is used again)."""
    try:
        if not core.process_alive(int(document.get("pid") or 0)):
            return False
    except (TypeError, ValueError):
        return False
    age = _age(document.get("updatedUtc"), now)
    return document.get("session") in holders or (age is not None and age <= SILENT_SEC)


def _describe(path: Path, document: dict, now: datetime, holders: set[str], home: Path | None) -> dict[str, Any]:
    if document.get("state") == "ended":
        activity = "ended"
    else:
        state = document.get("state")
        activity = (state if state in ("waiting", "running") else "starting") if _is_alive(document, now, holders) else "lost"
    project = str(document.get("project") or "")
    item: dict[str, Any] = {
        "id": path.stem, "session": document.get("session"), "pid": document.get("pid"), "title": document.get("title") or "unity run",
        "project": folder_name(project), "folder": project, "worktree": core.worktree_label(project), "log": document.get("log"),
        "activity": activity, "status": document.get("status"), "reason": document.get("reason"), "tests": document.get("tests"),
        "ageSec": _age(document.get("startedUtc"), now), "unitySec": None, "endedSec": None, "waiting": None, "progress": None}
    if activity in ("ended", "lost"):
        end = document.get("endedUtc") or document.get("updatedUtc")
        item["endedSec"] = _age(end, now)
        try:
            item["unitySec"] = max(0.0, round((core.parse_utc(end) - core.parse_utc(document["unityStartedUtc"])).total_seconds(), 1))
        except (KeyError, TypeError, ValueError, AttributeError):  # Unity never started
            pass
        return item
    item["unitySec"] = _age(document.get("unityStartedUtc"), now)
    waiting = document.get("waiting")
    if activity == "waiting" and isinstance(waiting, dict):  # written every 30 s: add the time since
        item["waiting"] = {**waiting, "waitedSec": round(float(waiting.get("waitedSec") or 0) + (_age(waiting.get("utc"), now) or 0), 1)}
    if activity == "running":
        item["progress"] = testprogress.read(testprogress.path_for(str(document.get("session") or ""), home))
    return item


def folder_name(path: str) -> str:
    """The last folder of a path, whichever system wrote it."""
    return re.split(r"[\\/]", path.rstrip("\\/"))[-1]


def overview(home: Path | None, now: datetime, holders: Iterable[str], limit: int) -> list[dict]:
    """The runs that go on now, then the `limit` that ended last. `holders`: the sessions that hold a lease. `activity` is `waiting`, `running`,
    `starting` or `ended`; `lost` is a run that was killed before it could write a result."""
    sessions = set(holders)
    current, past = [], []
    for path in _files(home):
        document = _read(path)
        if document is None:
            continue
        item = _describe(path, document, now, sessions, home)
        (past if item["activity"] in ("ended", "lost") else current).append(item)
    past.sort(key=lambda item: float("inf") if item["endedSec"] is None else item["endedSec"])
    return [*current, *past[:max(limit, 0)]]


# -- one run, for `job status`, `job watch` and `job cancel` ----------------------------------------------------------------------


def is_run_id(text: str) -> bool:
    return _ID.fullmatch(text) is not None


def _holders(home: Path | None) -> set[str]:
    from . import lease

    return {status.record.session for status in lease.LeaseManager(home).list_all() if status.state == "held" and status.record is not None}


def find(run_id: str, home: Path | None = None, now: Callable[[], datetime] = core.now) -> dict:
    """One run as in `overview`. Raises RunError when there is none with this id (the files of old runs are removed)."""
    path = folder(home) / f"{run_id}.json"
    document = _read(path) if is_run_id(run_id) else None
    if document is None:
        raise RunError(f"unknown run {run_id!r}; `valtrion job list` shows the runs that are kept")
    return _describe(path, document, now(), _holders(home), home)


def stop(run_id: str, home: Path | None = None, wait_sec: float = STOP_WAIT_SEC, sleep: Callable[[float], None] = time.sleep,
         monotonic: Callable[[], float] = time.monotonic) -> tuple[dict, bool]:
    """Ask a run to stop and wait until it has ended: (what `job cancel` prints, whether the run has ended). The run stops its own Unity and
    gives its leases back; this side only writes the request and never ends a process."""
    run = find(run_id, home)
    if run["activity"] == "ended":
        return {"jobId": run_id, "state": _final_state(run), "status": run["status"], "note": "already ended"}, True
    if run["activity"] == "lost":
        return {"jobId": run_id, "state": "lost", "status": None, "note": "its process is gone, there is nothing to stop"}, True
    (folder(home) / f"{run_id}.stop").write_text(f"requested {core.utc_now()}\n", encoding="utf-8")
    deadline = monotonic() + wait_sec
    while True:
        run = find(run_id, home)
        if run["activity"] == "ended":
            note = "stopped; its leases are released" if run["status"] == constants.CANCELLED else "it ended before the stop reached it"
            return {"jobId": run_id, "state": _final_state(run), "status": run["status"], "note": note}, True
        if run["activity"] == "lost":
            return {"jobId": run_id, "state": "lost", "status": None, "note": "its process is gone"}, True
        if monotonic() >= deadline:
            return {"jobId": run_id, "state": run["activity"], "status": None,
                    "note": f"asked to stop, but it has not ended within {wait_sec:g} s; look again with `valtrion job status {run_id}`"}, False
        sleep(0.25)


def _final_state(run: dict) -> str:
    return "cancelled" if run["status"] == constants.CANCELLED else "finished"
