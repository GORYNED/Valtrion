"""What the `job` commands print for a reader, human or agent: the list of jobs and Unity runs, and the end of a job's console log."""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any, Mapping, Sequence

from . import constants

PASS_LINES = 10
OTHER_LINES = 40
TAIL_BYTES = 8000


def duration(seconds: float | None) -> str:
    if seconds is None:
        return "?"
    total = int(seconds)
    if total < 60:
        return f"{total} s"
    if total < 3600:
        return f"{total // 60} min {total % 60} s"
    return f"{total // 3600} h {total % 3600 // 60} min"


def console_tail(directory: Path, status: str) -> list[str]:
    """The path of the job's console log and its last lines, indented so that nothing the command printed can be read as an event or as
    Valtrion's own result line. Empty when the job has no console log on this machine (a pipeline)."""
    log = directory / "console.log"
    try:
        with open(log, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - TAIL_BYTES))
            data = handle.read()
    except OSError:
        return []
    lines = data.decode("utf-8", "replace").splitlines()
    if size > TAIL_BYTES:
        lines = lines[1:] or lines  # the first piece of a cut is not a whole line
    shown = lines[-(PASS_LINES if status == constants.PASS else OTHER_LINES):]
    if not shown:
        return [f"The command printed nothing. Console log: {log}"]
    return ["Last lines the command printed:", *(f"  {line}" for line in shown), f"Console log: {log}"]


def _where(waiting: Mapping[str, Any]) -> str:
    held = f", {waiting['holder']}" if waiting.get("holder") else ""
    return f"waits for {waiting['resource']}{held}"


def _entry(job: Mapping[str, Any]) -> list[str]:
    activity = job["activity"]
    waiting = job.get("waiting") or {}
    if activity == "ended":
        label = job.get("status") or str(job.get("state") or "ended").upper()
    else:
        label = activity.upper()
    if activity == "waiting" and waiting.get("waitedSec") is not None:
        time_text = f"for {duration(waiting['waitedSec'])}"
    else:
        time_text = f"started {duration(job.get('ageSec'))} ago"
    lines = [f"  {label}  {job['id']}  project {job.get('project') or '-'}  {time_text}"]
    if activity == "waiting":
        lines.append(f"      {_where(waiting)}")
    elif activity == "lost":
        lines.append("      its runner is gone (killed, or lost in a reboot): this job has no result")
    elif activity == "ended" and job.get("reason"):
        lines.append(f"      {job['reason']}")
    if activity != "ended":
        command = " ".join((job.get("command") or "-").split())  # a command may hold line breaks (python -c)
        lines.append(f"      command: {command if len(command) <= 200 else command[:197] + '...'}")
    lines.append(f"      logs: {job.get('dir')}")
    return lines


def _tests(tests: Mapping[str, Any]) -> str:
    failed = f", {tests['failed']} failed" if tests.get("failed") else ""
    return f"{tests['done']} of {tests['total']} tests done{failed}"


def _unity_entry(run: Mapping[str, Any]) -> list[str]:
    activity = run["activity"]
    waiting = run.get("waiting") or {}
    label = (run.get("status") or "ENDED") if activity == "ended" else activity.upper()
    if activity == "waiting":
        time_text = f"for {duration(waiting.get('waitedSec'))}"
    elif activity == "running":
        time_text = f"Unity runs for {duration(run.get('unitySec'))}"
    elif activity in ("ended", "lost"):
        ran = f"Unity ran {duration(run['unitySec'])}, " if run.get("unitySec") is not None else ""
        time_text = f"{ran}ended {duration(run.get('endedSec'))} ago"
    else:
        time_text = f"started {duration(run.get('ageSec'))} ago"
    lines = [f"  {label}  {run['id']}  project {run.get('project') or '-'}  {run['title']}  {time_text}"]
    if activity == "waiting":
        why = f"; it waits for {waiting.get('resource')}: {waiting.get('holder')}" if waiting else ""
        lines.append(f"      Unity has not started{why}")
    elif activity == "running" and run.get("progress"):
        current = run["progress"].get("current")
        lines.append(f"      {_tests(run['progress'])}" + (f"; now: {current}" if current else ""))
    elif activity == "lost":
        lines.append("      its process is gone (killed, or lost in a reboot): this run has no result")
    elif activity == "ended":
        if run.get("reason"):
            lines.append(f"      {' '.join(str(run['reason']).split())}")
        if run.get("tests") and run.get("status") != constants.PASS and "the test that ran" not in str(run.get("reason")):
            lines.append(f"      {_tests(run['tests'])}")
    if run.get("log"):
        lines.append(f"      log: {run['log']}")
    return lines


def _resource(entry: Mapping[str, Any]) -> str:
    """`unity-project:<hash>` says nothing to a reader: the folder name of the project goes with it."""
    name = re.split(r"[\\/]", str(entry.get("worktree") or "").rstrip("\\/"))[-1]
    return f"{entry['resource']} ({name})" if name and str(entry["resource"]).startswith("unity-project:") else str(entry["resource"])


def job_overview(jobs: Sequence[Mapping[str, Any]], leases: Sequence[Mapping[str, Any]], limit: int,
                 unity_runs: Sequence[Mapping[str, Any]] = ()) -> list[str]:
    """The text of `valtrion job list`. `unity_runs`: see `unityruns.overview`."""
    groups: dict[str, list] = {"running": [], "waiting": [], "starting": [], "lost": [], "ended": []}
    for job in jobs:
        groups[job["activity"]].append(job)
    unity: dict[str, list] = {"running": [], "waiting": [], "starting": [], "lost": [], "ended": []}
    for run in unity_runs:
        unity[run["activity"]].append(run)
    counts = {name: len(groups[name]) + len(unity[name]) for name in groups}
    current = [run for name in ("running", "waiting", "starting") for run in unity[name]]
    known = {job["id"] for job in jobs} | {run["session"] for run in current}
    others = [entry for entry in leases if entry.get("state") == "held" and entry.get("session") not in known]
    lines = [f"Valtrion jobs and Unity runs of all projects and sessions on this machine: {counts['running']} running, {counts['waiting']} waiting"
             + (f", {counts['starting']} starting" if counts["starting"] else "")
             + (f", {len(groups['lost'])} without a runner" if groups["lost"] else "")]
    for name in ("running", "waiting", "starting", "lost"):
        for job in groups[name]:
            lines += _entry(job)
    if current:
        lines.append("Unity runs (`valtrion unity run`; stop one with `valtrion job cancel <id>`):")
        for run in current:
            lines += _unity_entry(run)
    if others:
        lines.append("Held outside these jobs:")
        lines += [f"  {_resource(entry)}  {entry.get('purpose') or entry.get('owner') or '-'}  for {duration(entry.get('heldSec'))}" for entry in others]
    if groups["ended"] and limit > 0:
        lines.append("Ended most recently:")
        for job in groups["ended"][:limit]:
            lines += _entry(job)
    past = [run for run in unity_runs if run["activity"] in ("lost", "ended")][:max(limit, 0)]
    if past:
        lines.append("Unity runs that ended most recently:")
        for run in past:
            lines += _unity_entry(run)
    lines.append("Programs started without Valtrion are not listed.")
    return lines
