"""The dashboard: the snapshot it builds from what Valtrion keeps on disk, and the local server that shows it."""
from __future__ import annotations

import http.client
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from valtrion import core, dashboard, dashboardcmd, dashboardpage, dashboardserver, lease, unityguard, unityruns


class FakeProbe(unityguard.Probe):
    os_name = "windows"

    def __init__(self, processes=None, free=4096.0) -> None:
        self._processes = processes
        self._free = free
        self.calls = 0

    def processes(self):
        self.calls += 1
        return self._processes

    def free_memory_mib(self):
        return self._free


EDITOR = r"C:\Program Files\Unity\Hub\Editor\6000.6.8f1\Editor\Unity.exe"


def editor(pid: int, arguments: str) -> unityguard.Proc:
    return unityguard.Proc(pid, 1, EDITOR, f'"{EDITOR}" {arguments}')


class HomeCase(unittest.TestCase):
    def setUp(self) -> None:
        self.home = Path(tempfile.mkdtemp(prefix="valtrion-dash-"))
        self.addCleanup(lambda: shutil.rmtree(self.home, ignore_errors=True))

    def add_job(self, name: str, state: str = "finished", status: str = "PASS", events: list[dict] | None = None) -> Path:
        directory = self.home / "artifacts" / "Game" / "abc12345" / name
        directory.mkdir(parents=True)
        (directory / "job.json").write_text(json.dumps({
            "jobId": name, "kind": "pipeline", "state": state, "status": status, "reason": "all fine", "createdUtc": "2026-11-05T10:00:00.000Z",
            "updatedUtc": "2026-11-05T10:05:00.000Z", "host": "h", "pid": 999999,
            "watchdog": {"stallSec": 600, "timeoutSec": 7200, "lastProgressUtc": "2026-11-05T10:04:00.000Z"}}), encoding="utf-8")
        (directory / "events.jsonl").write_text("\n".join(json.dumps(event) for event in (events or [])), encoding="utf-8")
        (self.home / "jobs").mkdir(exist_ok=True)
        (self.home / "jobs" / f"{name}.json").write_text(json.dumps({"dir": str(directory)}), encoding="utf-8")
        return directory


class SnapshotTests(HomeCase):
    def test_an_empty_home_gives_an_empty_picture(self) -> None:
        snapshot = dashboard.Collector(self.home, FakeProbe([])).snapshot()
        self.assertEqual(dashboard.SCHEMA, snapshot["schema"])
        self.assertEqual([], snapshot["leases"])
        self.assertEqual([], snapshot["jobs"])
        self.assertEqual({"readable": True, "editors": [], "outside": []}, snapshot["unity"])
        self.assertEqual([], snapshot["unityRuns"])
        self.assertEqual(0, snapshot["waiting"])
        self.assertIsNone(snapshot["slots"]["heldBack"])

    def test_a_held_lease_is_listed_with_its_holder(self) -> None:
        manager = lease.LeaseManager(self.home)
        manager.acquire("unity-editor:slot1", "me@host", "unity-run-1", 300, "EditMode tests", os.getpid())
        entries = dashboard.leases(self.home, core.now())
        self.assertEqual(["unity-editor:slot1"], [entry["resource"] for entry in entries])
        self.assertEqual("held", entries[0]["state"])
        self.assertEqual("EditMode tests", entries[0]["purpose"])
        self.assertEqual("me@host", entries[0]["owner"])

    def test_steps_and_the_phase_come_from_the_events(self) -> None:
        events = [
            {"type": "step.started", "step": "1:build"}, {"type": "step.finished", "step": "1:build", "status": "PASS"},
            {"type": "step.started", "step": "2:run"}, {"type": "progress", "message": "phase: on-device", "data": {"phase": "on-device"}}]
        self.add_job("job-1", "running", "RUNNING", events)
        job = dashboard.job_list(self.home, core.now())[0]
        self.assertEqual([{"step": "1:build", "status": "PASS"}, {"step": "2:run", "status": "running"}], job["steps"])
        self.assertEqual("2:run", job["currentStep"])
        self.assertEqual("on-device", job["phase"])
        self.assertEqual("Game", job["project"])
        self.assertFalse(job["active"], "its runner process does not exist")

    def test_a_damaged_job_is_skipped_not_fatal(self) -> None:
        self.add_job("good")
        (self.home / "jobs" / "bad.json").write_text("{not json", encoding="utf-8")
        (self.home / "jobs" / "gone.json").write_text(json.dumps({"dir": str(self.home / "nowhere")}), encoding="utf-8")
        self.assertEqual(["good"], [job["id"] for job in dashboard.job_list(self.home, core.now())])

    def test_unity_editors_are_listed_and_workers_are_marked(self) -> None:
        probe = FakeProbe([
            editor(10, '-batchmode -projectPath "C:\\work\\Game" -runTests -testPlatform EditMode'),
            editor(11, '"-adb2" "-batchMode" "-name" "AssetImportWorkerHW0" "-projectPath" "C:/work/Game"'),
            unityguard.Proc(12, 1, r"C:\Program Files\Unity Hub\resources\unity.exe", "unity.exe serve")])
        result = dashboard.unity_editors(probe)
        self.assertEqual([10, 11], [item["pid"] for item in result["editors"]])
        first, worker = result["editors"]
        self.assertEqual(r"C:\work\Game", first["project"])
        self.assertTrue(first["tests"] and first["batch"] and not first["worker"])
        self.assertTrue(worker["worker"])

    def test_an_unreadable_process_list_is_said_so(self) -> None:
        self.assertEqual({"readable": False, "editors": [], "outside": []}, dashboard.unity_editors(FakeProbe(None)))

    def test_the_process_list_is_not_taken_at_every_snapshot(self) -> None:
        probe = FakeProbe([])
        ticks = iter(range(0, 1000))
        collector = dashboard.Collector(self.home, probe, process_ttl_sec=6.0, clock=lambda: float(next(ticks)))
        collector.snapshot()
        collector.snapshot()
        self.assertEqual(1, probe.calls)
        for _ in range(7):
            next(ticks)
        collector.snapshot()
        self.assertEqual(2, probe.calls)


class HeldBackTests(HomeCase):
    """A free slot that a new run could not take now is not shown as simply free."""
    BATCH = '-batchmode -projectPath "C:\\work\\MyGame" -runTests'

    def held_back(self, processes, free=4096.0):
        return dashboard.Collector(self.home, FakeProbe(processes, free)).snapshot()["slots"]["heldBack"]

    def test_unity_work_outside_the_leases_holds_the_slots_back_and_is_named(self) -> None:
        self.assertEqual("Unity runs outside Valtrion (MyGame)", self.held_back([editor(4000001, self.BATCH)]))

    def test_an_editor_below_a_lease_holder_does_not(self) -> None:
        lease.LeaseManager(self.home).acquire("unity-editor:slot1", "me@host", "unity-run-1", 300, "tests", os.getpid())
        inside = unityguard.Proc(4000001, os.getpid(), EDITOR, f'"{EDITOR}" {self.BATCH}')
        own = unityguard.Proc(os.getpid(), 1, r"C:\Python\python.exe", "python -m valtrion unity run")
        self.assertIsNone(self.held_back([own, inside]))

    def test_a_run_that_starts_while_the_processes_are_read_does_not(self) -> None:
        holders = iter([set(), {4000001}])
        self.assertEqual([], dashboard.unity_editors(FakeProbe([editor(4000001, self.BATCH)]), lambda: next(holders))["outside"])

    def test_an_open_editor_of_another_project_does_not(self) -> None:
        project = self.home / "MyGame"
        (project / "ProjectSettings").mkdir(parents=True)
        with mock.patch.object(unityguard.os.path, "isabs", return_value=True):
            self.assertIsNone(self.held_back([editor(4000001, f'-projectPath "{project}"')]))

    def test_too_little_memory_does(self) -> None:
        self.assertEqual("only 900 MiB of memory are free, 2048 MiB are needed", self.held_back([], 900.0))

    def test_checks_that_are_off_hold_nothing_back(self) -> None:
        (self.home / "host.json").write_text(json.dumps({"unityGuard": {"orphanEditors": False, "minFreeMemoryMiB": 0}}), encoding="utf-8")
        self.assertIsNone(self.held_back([editor(4000001, self.BATCH)], 100.0))


class UnityRunsInTheSnapshotTests(HomeCase):
    def test_a_run_that_stands_in_no_line_is_counted_and_one_in_a_line_only_once(self) -> None:
        record = unityruns.Recorder(self.home, "unity-run-1", "Unity tests (EditMode)", Path("/work/MyGame"), Path("/work/e.log"))
        record.waiting("a free Unity Editor slot", "a Unity Editor runs outside any lease: pid 4", 12)
        collector = dashboard.Collector(self.home, FakeProbe([]))
        snapshot = collector.snapshot()
        self.assertEqual(1, snapshot["waiting"])
        run = snapshot["unityRuns"][0]
        self.assertEqual(("MyGame", "waiting"), (run["project"], run["activity"]))
        self.assertFalse({"log", "folder"} & set(run), "paths of this machine are not sent to other hosts")
        manager = lease.LeaseManager(self.home)
        for session in ("unity-run-1", "other"):
            manager._enqueue("unity-editor", "me@host", session, os.getpid(), 300)  # noqa: SLF001
        self.assertEqual(2, collector.snapshot()["waiting"])

    def test_ended_runs_stay_in_the_picture(self) -> None:
        unityruns.Recorder(self.home, "unity-run-1", "Unity tests (PlayMode)", Path("/work/MyGame")).end("STALL", "no progress for 600 s")
        run = dashboard.Collector(self.home, FakeProbe([])).snapshot()["unityRuns"][0]
        self.assertEqual(("ended", "STALL", "no progress for 600 s"), (run["activity"], run["status"], run["reason"]))


class DeviceTests(HomeCase):
    def test_devices_show_who_uses_them(self) -> None:
        (self.home / "registry.json").write_text(json.dumps({"devices": [
            {"id": "ios:AAA", "platform": "ios", "model": "iPad (10th generation)", "os": "iPadOS 27.2", "evidence": "physical", "online": True},
            {"id": "ios:BBB", "platform": "ios", "class": "iphone", "evidence": "emulator", "online": False}, {"no": "id"}]}), encoding="utf-8")
        lease.LeaseManager(self.home).acquire("device:ios:AAA", "me@mac", "pipeline-1", 300, "app.record-playback", os.getpid())
        result = dashboard.devices(self.home, dashboard.leases(self.home, core.now()))
        self.assertEqual(["ios:AAA", "ios:BBB"], [device["id"] for device in result])
        self.assertTrue(result[0]["busy"])
        self.assertEqual("app.record-playback", result[0]["purpose"])
        self.assertFalse(result[1]["busy"])
        self.assertFalse(result[1]["online"])

    def test_no_registry_is_no_devices(self) -> None:
        self.assertEqual([], dashboard.devices(self.home, []))


class SlotTests(HomeCase):
    def test_every_slot_is_listed_free_or_held(self) -> None:
        manager = lease.LeaseManager(self.home)
        manager.acquire("unity-editor:slot2", "me@host", "unity-run-7", 300, "EditMode tests", os.getpid())
        manager.acquire("unity-project:abc", "me@host", "unity-run-7", 300, "EditMode tests", os.getpid(), worktree=r"C:\work\Game")
        result = dashboard.slots(self.home, dashboard.leases(self.home, core.now()))
        self.assertEqual(2, result["capacity"])
        self.assertEqual(["free", "held"], [slot["state"] for slot in result["unityEditor"]])
        self.assertEqual(r"C:\work\Game", result["unityEditor"][1]["project"])

    def test_the_host_setting_changes_how_many_slots_there_are(self) -> None:
        (self.home / "host.json").write_text(json.dumps({"unityEditorSlots": 3}), encoding="utf-8")
        self.assertEqual(3, len(dashboard.slots(self.home, [])["unityEditor"]))

    def test_a_device_without_the_flag_is_exclusive_like_the_registry_says(self) -> None:
        (self.home / "registry.json").write_text(json.dumps({"devices": [
            {"id": "ios:A", "model": "iPad", "exclusive": True}, {"id": "editor:mac", "model": "Unity Editor", "exclusive": False}]}), encoding="utf-8")
        flags = {device["id"]: device["exclusive"] for device in dashboard.devices(self.home, [])}
        self.assertEqual({"ios:A": True, "editor:mac": False}, flags)


class TestProgressTests(HomeCase):
    def write(self, name: str, document) -> Path:
        path = self.home / "progress" / name
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps(document) if not isinstance(document, str) else document, encoding="utf-8")
        return path

    def good(self, **changes) -> dict:
        return {"schema": "gdv.testprogress/1", "state": "running", "total": 361, "done": 120, "passed": 118, "failed": 2, "skipped": 0,
                "current": "Ns.Fixture.Test", **changes}

    def test_a_report_is_read_as_numbers_with_a_fraction(self) -> None:
        from valtrion import testprogress

        result = testprogress.read(self.write("a.json", self.good()))
        self.assertEqual((361, 120, 2), (result["total"], result["done"], result["failed"]))
        self.assertAlmostEqual(120 / 361, result["fraction"])
        self.assertEqual("Ns.Fixture.Test", result["current"])

    def test_nothing_sensible_is_nothing(self) -> None:
        from valtrion import testprogress

        self.assertIsNone(testprogress.read(self.home / "progress" / "missing.json"))
        self.assertIsNone(testprogress.read(self.write("b.json", "{not json")))
        self.assertIsNone(testprogress.read(self.write("c.json", self.good(schema="other/1"))))
        self.assertIsNone(testprogress.read(self.write("d.json", self.good(total=-1))))
        self.assertIsNone(testprogress.read(self.write("e.json", {"schema": "gdv.testprogress/1", "state": "running"})))

    def test_a_run_with_no_tests_counted_yet_has_no_fraction(self) -> None:
        from valtrion import testprogress

        self.assertIsNone(testprogress.read(self.write("f.json", self.good(total=0, done=0)))["fraction"])

    def test_the_slot_of_a_run_carries_its_report(self) -> None:
        from valtrion import testprogress

        manager = lease.LeaseManager(self.home)
        manager.acquire("unity-editor:slot1", "me@host", "unity-run-5", 300, "EditMode tests", os.getpid())
        testprogress.path_for("unity-run-5", self.home).parent.mkdir(exist_ok=True)
        testprogress.path_for("unity-run-5", self.home).write_text(json.dumps(self.good()), encoding="utf-8")
        held = dashboard.slots(self.home, dashboard.leases(self.home, core.now()))["unityEditor"]
        self.assertEqual(120, held[0]["progress"]["done"])
        self.assertNotIn("progress", held[1])


class WorktreeNameTests(unittest.TestCase):
    HOME = Path("C:/Users/dev")

    def label(self, path) -> str:
        return core.worktree_label(path, self.HOME)

    def test_the_session_folder_in_the_users_worktrees_names_the_session(self) -> None:
        self.assertEqual("task-ab12cd", self.label(r"C:\Users\dev\.claude\worktrees\Game-SDK\task-ab12cd\tools\Sample"))
        self.assertEqual("session-x", self.label("C:/Users/dev/.claude/worktrees/Repo/session-x"))

    def test_a_worktree_inside_a_repository_names_the_session_too(self) -> None:
        self.assertEqual("agent-1", self.label(r"D:\Projects\Repo\.claude\worktrees\agent-1\core"))

    def test_other_paths_have_no_session_name(self) -> None:
        for path in (None, "", r"D:\Projects\Repo\core", r"C:\Users\dev\.claude\worktrees", r"C:\Users\dev\.claude\worktrees\OnlyRepo"):
            self.assertEqual("", self.label(path), path)

    def test_a_posix_path_works_too(self) -> None:
        self.assertEqual("task-1", core.worktree_label("/Users/me/.claude/worktrees/Game/task-1/x", Path("/Users/me")))


class AlivenessTests(HomeCase):
    def test_the_slot_says_how_long_ago_the_editor_last_reported(self) -> None:
        from valtrion import testprogress

        manager = lease.LeaseManager(self.home)
        manager.acquire("unity-editor:slot1", "me@host", "unity-run-8", 300, "EditMode", os.getpid())
        path = testprogress.path_for("unity-run-8", self.home)
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps({"schema": "gdv.testprogress/1", "state": "running", "total": 10, "done": 3, "passed": 3, "failed": 0, "skipped": 0,
                                    "current": "A.B", "startedUtc": "2026-11-05T10:00:00.000Z", "utc": "2026-11-05T10:00:30.000Z",
                                    "mainUtc": "2026-11-05T10:00:10.000Z"}), encoding="utf-8")
        later = core.parse_utc("2026-11-05T10:00:50.000Z")
        progress = dashboard.slots(self.home, dashboard.leases(self.home, later), later)["unityEditor"][0]["progress"]
        self.assertEqual(20.0, progress["updatedSec"], "the process wrote the file 20 s ago")
        self.assertEqual(40.0, progress["mainSec"], "its main thread has been busy for 40 s")
        self.assertEqual("2026-11-05T10:00:00.000Z", progress["startedUtc"])

    def test_the_slot_carries_the_name_of_the_working_copy(self) -> None:
        manager = lease.LeaseManager(self.home)
        manager.acquire("unity-editor:slot1", "me@host", "unity-run-9", 300, "EditMode", os.getpid())
        manager.acquire("unity-project:abc", "me@host", "unity-run-9", 300, "EditMode", os.getpid(),
                        worktree=str(Path.home() / ".claude" / "worktrees" / "Game-SDK" / "task-ab12cd" / "tools" / "Sample"))
        slot = dashboard.slots(self.home, dashboard.leases(self.home, core.now()))["unityEditor"][0]
        self.assertEqual("task-ab12cd", slot["worktree"])


class DeviceProgressTests(HomeCase):
    def job(self, plan_steps: int | None = 3, relative: bool = False) -> Path:
        directory = self.add_job("job-dev", "running", "RUNNING")
        base = self.home / "plans"
        base.mkdir()
        plan = base / "run.plan.json"
        if plan_steps is not None:
            plan.write_text(json.dumps({"steps": [{"type": "wait"}] * plan_steps}), encoding="utf-8")
        stage = {"stage": "run", "plan": "run.plan.json" if relative else str(plan)}
        (directory / "spec.json").write_text(json.dumps({"payload": {"inline": {"stages": [{"stage": "build"}, {"stage": "install"}, stage]},
                                                                    "baseDir": str(base)}}), encoding="utf-8")
        return directory

    def beat(self, directory: Path, **changes) -> None:
        folder = directory / "runs" / "03-plan" / "device-poll" / "run-1"
        folder.mkdir(parents=True, exist_ok=True)
        document = {"schema": "gdv.heartbeat/1", "runId": "run-1", "seq": 4, "utc": "2026-11-05T10:04:30.000Z", "state": "running",
                    "stepIndex": 1, "stepType": "wait", "elapsedMs": 9000, **changes}
        (folder / "heartbeat.json").write_text(json.dumps(document), encoding="utf-8")

    def test_the_step_counts_from_one_against_the_plan(self) -> None:
        directory = self.job()
        self.beat(directory)
        progress = dashboard.device_progress(directory, "3:run", core.now())
        self.assertEqual((2, 3, "wait"), (progress["step"], progress["total"], progress["stepType"]))

    def test_a_relative_plan_is_found_next_to_the_pipeline_file(self) -> None:
        directory = self.job(relative=True)
        self.beat(directory)
        self.assertEqual(3, dashboard.device_progress(directory, "3:run", core.now())["total"])

    def test_a_finished_harness_is_all_steps_done(self) -> None:
        directory = self.job()
        self.beat(directory, state="done", stepIndex=-1)
        self.assertEqual((3, 3), tuple(dashboard.device_progress(directory, "3:run", core.now())[key] for key in ("step", "total")))

    def test_before_the_first_step_it_is_step_zero(self) -> None:
        directory = self.job()
        self.beat(directory, state="starting", stepIndex=-1)
        self.assertEqual(0, dashboard.device_progress(directory, "3:run", core.now())["step"])

    def test_without_a_plan_file_the_step_has_no_total(self) -> None:
        directory = self.job(plan_steps=None)
        self.beat(directory)
        progress = dashboard.device_progress(directory, "3:run", core.now())
        self.assertEqual(2, progress["step"])
        self.assertIsNone(progress["total"])

    def test_no_heartbeat_is_no_progress(self) -> None:
        self.assertIsNone(dashboard.device_progress(self.job(), "3:run", core.now()))

    def test_an_active_job_in_the_list_carries_it(self) -> None:
        directory = self.job()
        self.beat(directory)
        from unittest import mock

        with mock.patch.object(dashboard.jobs, "_runner_is_ours", return_value=True):
            listed = dashboard.job_list(self.home, core.now())[0]
        self.assertTrue(listed["active"])
        self.assertEqual(2, listed["device"]["step"])


class MemoryTests(unittest.TestCase):
    def test_windows_output_is_read(self) -> None:
        text = json.dumps({"total": 33554432, "free": 4194304, "procs": [
            {"id": 10, "name": "Unity", "ws": 4 * 2 ** 30}, {"id": 11, "name": "chrome", "ws": 2 ** 30}, {"id": 12, "name": "chrome", "ws": 2 ** 29}]})
        overview = dashboard.parse_windows_memory("banner\n" + text)
        self.assertEqual(32768, overview["totalMiB"])
        self.assertEqual(4096, overview["freeMiB"])
        self.assertEqual([4096, 1024, 512], [round(item["mib"]) for item in overview["processes"]])

    def test_ps_output_is_read_and_a_path_is_cut_to_the_program(self) -> None:
        text = "  1  2048 /sbin/launchd\n  50 1048576 /Applications/Unity/Hub/Editor/6000.6.8f1/Unity.app/Contents/MacOS/Unity\n"
        overview = dashboard.parse_ps_memory(text, 16384.0, 8000.0)
        self.assertEqual(["launchd", "Unity"], [item["name"] for item in overview["processes"]])
        self.assertEqual(1024, round(overview["processes"][1]["mib"]))

    def test_unreadable_memory_output_gives_nothing(self) -> None:
        self.assertIsNone(dashboard.parse_windows_memory("not json"))
        self.assertIsNone(dashboard.parse_windows_memory(None))
        self.assertIsNone(dashboard.parse_ps_memory("", 1.0, 1.0))
        self.assertIsNone(dashboard.parse_ps_memory("1 2 x", None, 1.0))

    def test_programs_are_grouped_and_unity_is_named_by_project(self) -> None:
        processes = [{"pid": 1, "name": "chrome.exe", "mib": 300.0}, {"pid": 2, "name": "chrome.exe", "mib": 200.0},
                     {"pid": 3, "name": "Unity", "mib": 4000.0}, {"pid": 4, "name": "Unity", "mib": 900.0}, {"pid": 5, "name": "tiny", "mib": 1.0}]
        groups = dashboard.memory_groups(processes, {3: "Unity · Game", 4: "Unity · Game"}, limit=2)
        self.assertEqual(["Unity · Game", "chrome"], [group["label"] for group in groups[:2]])
        self.assertEqual(4900, groups[0]["mib"])
        self.assertTrue(groups[0]["unity"])
        self.assertEqual(500, groups[1]["mib"])
        self.assertEqual(2, groups[1]["count"])
        self.assertTrue(groups[2]["other"], "what does not fit is summed up, not dropped")

    def test_the_machine_block_carries_the_breakdown_when_the_probe_has_one(self) -> None:
        class Probe(FakeProbe):
            def memory_overview(self):
                return {"totalMiB": 16000.0, "freeMiB": 4000.0, "processes": [{"pid": 9, "name": "Unity", "mib": 3000.0}]}

        editors = {"readable": True, "editors": [{"pid": 9, "project": "C:\\work\\Game", "worker": False}]}
        result = dashboard.machine(Path(tempfile.gettempdir()), Probe([]), editors)
        self.assertEqual(12000, result["memory"]["usedMiB"])
        self.assertEqual("Unity · Game", result["memory"]["groups"][0]["label"])

    def test_a_probe_that_cannot_say_leaves_the_block_empty(self) -> None:
        self.assertIsNone(dashboard.machine(Path(tempfile.gettempdir()), FakeProbe([]))["memory"])


class Entry:
    def __init__(self, host_id: str, os_name: str = "macos") -> None:
        self.id, self.os, self.kind = host_id, os_name, "ssh"


def answer(stdout: str = "", stderr: str = "", code: int | None = 0, timed_out: bool = False):
    from valtrion.transport import CommandResult

    return CommandResult(code, stdout, stderr, timed_out)


class RemoteTests(HomeCase):
    def snapshot_text(self) -> str:
        return "Last login: today\n" + json.dumps(dashboard.Collector(self.home, FakeProbe([])).snapshot())

    def test_a_host_that_answers_gives_its_snapshot_around_a_login_banner(self) -> None:
        result = dashboard.fetch_remote(Entry("mac"), call=lambda args: answer(self.snapshot_text()))
        self.assertTrue(result["ok"])
        self.assertEqual(dashboard.SCHEMA, result["snapshot"]["schema"])

    def test_the_command_asked_is_the_snapshot(self) -> None:
        asked = []
        dashboard.fetch_remote(Entry("mac"), call=lambda args: asked.append(list(args)) or answer(self.snapshot_text()))
        self.assertEqual([["dashboard", "--snapshot"]], asked)

    def test_an_old_valtrion_is_called_legacy_and_told_to_sync(self) -> None:
        result = dashboard.fetch_remote(Entry("mac"), call=lambda args: answer(stderr="valtrion: error: argument command: invalid choice: 'dashboard'", code=2))
        self.assertTrue(result["ok"])
        self.assertTrue(result["legacy"])
        self.assertIn("hosts sync", result["note"])

    def test_a_dead_connection_is_an_error_with_the_last_line(self) -> None:
        result = dashboard.fetch_remote(Entry("mac"), call=lambda args: answer(stderr="ssh: connect to host x port 22\nConnection refused", code=255))
        self.assertFalse(result["ok"])
        self.assertEqual("Connection refused", result["error"])

    def test_a_timeout_is_an_error(self) -> None:
        result = dashboard.fetch_remote(Entry("mac"), call=lambda args: answer(code=None, timed_out=True))
        self.assertFalse(result["ok"])
        self.assertIn("no answer", result["error"])

    def test_an_answer_that_is_not_a_snapshot_is_an_error(self) -> None:
        result = dashboard.fetch_remote(Entry("mac"), call=lambda args: answer('{"hello": 1}'))
        self.assertFalse(result["ok"])


class FleetTests(HomeCase):
    def fleet(self, fetch, hosts=None, clock=None, refresh_sec=8.0, background=False):
        return dashboard.Fleet(self.home, dashboard.Collector(self.home, FakeProbe([])), hosts or (lambda: [Entry("mac")]), fetch, refresh_sec,
                               clock or (lambda: 0.0), background)

    def test_this_machine_comes_first_and_the_other_hosts_follow(self) -> None:
        fleet = self.fleet(lambda entry: {"id": entry.id, "os": entry.os, "ok": True, "snapshot": {"schema": dashboard.SCHEMA}})
        document = fleet.snapshot()
        self.assertEqual(dashboard.SCHEMA, document["schema"])
        self.assertEqual(["mac"], [remote["id"] for remote in document["remotes"]])
        self.assertTrue(document["remotes"][0]["ok"])

    def test_a_host_is_asked_again_only_after_the_refresh_time(self) -> None:
        calls = []
        now = [0.0]
        fleet = self.fleet(lambda entry: calls.append(entry.id) or {"id": entry.id, "os": entry.os, "ok": True}, clock=lambda: now[0])
        fleet.snapshot()
        now[0] = 3.0
        fleet.snapshot()
        self.assertEqual(1, len(calls))
        now[0] = 9.0
        document = fleet.snapshot()
        self.assertEqual(2, len(calls))
        self.assertEqual(0.0, document["remotes"][0]["ageSec"])

    def test_an_answer_from_before_an_idle_time_is_not_shown_as_the_present(self) -> None:
        import threading

        now, block = [0.0], threading.Event()
        answers = iter([None, block])
        self.addCleanup(block.set)

        def fetch(entry):
            wait = next(answers)
            if wait is not None:
                wait.wait(10)
            return {"id": entry.id, "os": entry.os, "ok": True}

        fleet = self.fleet(fetch, clock=lambda: now[0], background=True)
        for _ in range(100):
            if fleet.snapshot()["remotes"][0].get("ok"):
                break
            time.sleep(0.02)
        now[0] = 60.0
        self.assertEqual(60.0, fleet.snapshot()["remotes"][0]["ageSec"])
        now[0] = 3600.0
        self.assertTrue(fleet.snapshot()["remotes"][0]["loading"])

    def test_a_host_that_fails_does_not_break_the_page(self) -> None:
        def broken(entry):
            raise RuntimeError("boom")

        document = self.fleet(broken).snapshot()
        self.assertFalse(document["remotes"][0]["ok"])
        self.assertIn("boom", document["remotes"][0]["error"])
        self.assertEqual(dashboard.SCHEMA, document["schema"])

    def test_an_unreadable_hosts_file_leaves_this_machine_intact(self) -> None:
        def unreadable():
            raise ValueError("hosts.json is damaged")

        document = self.fleet(lambda entry: {}, hosts=unreadable).snapshot()
        self.assertEqual([], document["remotes"])
        self.assertIn("damaged", document["remotesError"])

    def test_a_slow_host_shows_as_loading_and_the_page_does_not_wait(self) -> None:
        import threading

        release = threading.Event()
        fleet = self.fleet(lambda entry: release.wait(10) and {"id": entry.id, "os": entry.os, "ok": True}, background=True)
        try:
            self.assertTrue(fleet.snapshot()["remotes"][0]["loading"])
        finally:
            release.set()


class BackgroundTests(HomeCase):
    def test_an_old_process_list_is_shown_while_a_new_one_is_read(self) -> None:
        import threading
        import time

        release = threading.Event()

        class SlowProbe(FakeProbe):
            def processes(self):
                self.calls += 1
                if self.calls > 1:
                    release.wait(10)
                return []

        probe = SlowProbe([])
        ticks = iter(range(0, 1000, 10))
        collector = dashboard.Collector(self.home, probe, process_ttl_sec=5.0, clock=lambda: float(next(ticks)), background=True)
        collector.snapshot()  # nothing cached yet: this one waits
        started = time.monotonic()
        collector.snapshot()  # out of date: answers at once from the cache
        self.assertLess(time.monotonic() - started, 5.0)
        release.set()
        for _ in range(100):
            if probe.calls >= 2:
                break
            time.sleep(0.05)
        self.assertGreaterEqual(probe.calls, 2)

    def test_after_an_idle_time_the_process_list_is_read_before_the_answer(self) -> None:
        now, probe = [0.0], FakeProbe([])
        collector = dashboard.Collector(self.home, probe, clock=lambda: now[0], background=True)
        collector.snapshot()
        probe._processes = [editor(10, "-batchmode")]
        now[0] = 3600.0
        self.assertEqual([10], [item["pid"] for item in collector.snapshot()["unity"]["editors"]])


class ServerTests(HomeCase):
    def setUp(self) -> None:
        super().setUp()
        self.server, self.state = dashboardserver.start(self.home, port=47900, collector=dashboard.Collector(self.home, FakeProbe([])))
        self.stopped = False
        self.addCleanup(self.shutdown)
        self.port = self.state["port"]

    def shutdown(self) -> None:
        if not self.stopped:
            self.stopped = True
            dashboardserver.stop(self.server, self.home)

    def request(self, method: str, path: str, headers: dict | None = None, host: str | None = None):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        merged = {"Host": host or f"127.0.0.1:{self.port}", **(headers or {})}
        connection.request(method, path, headers=merged)
        response = connection.getresponse()
        body = response.read()
        connection.close()
        return response, body

    def test_the_start_asks_no_name_service(self) -> None:
        """A resolver that does not answer held the start back for 35 s."""
        with mock.patch("socket.getfqdn", side_effect=AssertionError("a name lookup")):
            server, state = dashboardserver.start(self.home, port=47950, collector=dashboard.Collector(self.home, FakeProbe([])))
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.assertEqual(("127.0.0.1", state["port"]), (server.server_name, server.server_port))

    def test_the_state_file_names_the_port_and_the_token(self) -> None:
        state = dashboardserver.read_state(self.home)
        self.assertEqual(self.port, state["port"])
        self.assertEqual(48, len(state["token"]))

    def test_nothing_is_served_without_the_token(self) -> None:
        for path in ("/", "/api/snapshot", "/favicon.png"):
            response, _ = self.request("GET", path)
            self.assertEqual(403, response.status, path)

    def test_the_link_with_the_token_sets_a_cookie_and_the_page_follows(self) -> None:
        response, _ = self.request("GET", f"/?t={self.state['token']}")
        self.assertEqual(303, response.status)
        self.assertEqual("/", response.getheader("Location"))
        cookie = response.getheader("Set-Cookie")
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Strict", cookie)
        page, body = self.request("GET", "/", {"Cookie": cookie.split(";")[0]})
        self.assertEqual(200, page.status)
        self.assertIn(b"<title>Valtrion</title>", body)

    def test_a_wrong_token_is_refused(self) -> None:
        response, _ = self.request("GET", "/?t=" + "0" * 48)
        self.assertEqual(403, response.status)

    def test_a_foreign_host_name_is_refused_even_with_the_token(self) -> None:
        response, _ = self.request("GET", f"/?t={self.state['token']}", host="evil.example:80")
        self.assertEqual(403, response.status)

    def test_the_snapshot_is_json(self) -> None:
        response, body = self.request("GET", "/api/snapshot", {"X-Valtrion-Token": self.state["token"]})
        self.assertEqual(200, response.status)
        self.assertEqual(dashboard.SCHEMA, json.loads(body)["schema"])
        self.assertEqual("no-store", response.getheader("Cache-Control"))

    def test_it_is_read_only(self) -> None:
        for method in ("POST", "PUT", "DELETE", "PATCH"):
            response, _ = self.request(method, "/api/snapshot", {"X-Valtrion-Token": self.state["token"]})
            self.assertEqual(405, response.status, method)

    def test_health_needs_no_token_and_says_nothing_else(self) -> None:
        response, body = self.request("GET", "/api/health")
        self.assertEqual(200, response.status)
        self.assertEqual({"ok", "pid"}, set(json.loads(body)))

    def test_the_server_stops_and_removes_its_state(self) -> None:
        self.shutdown()
        self.assertIsNone(dashboardserver.read_state(self.home))
        with self.assertRaises(OSError):
            self.request("GET", "/api/health")


@unittest.skipIf(os.name == "nt", "on Windows the command starts a background process and returns")
class LinkTests(HomeCase):
    def test_the_link_reaches_a_file_while_the_dashboard_runs(self):
        """An agent starts the command in the background and reads the link from the file its output goes to."""
        environment = {key: value for key, value in os.environ.items() if key != "PYTHONUNBUFFERED"}
        environment["VALTRION_HOME"] = str(self.home)
        output = self.home / "dashboard.txt"
        with open(output, "wb") as stream:
            process = subprocess.Popen([sys.executable, "-m", "valtrion", "dashboard", "--no-open", "--port", "0"], stdout=stream,
                                       stderr=subprocess.STDOUT, env=environment, cwd=Path(core.__file__).resolve().parents[1])
        try:
            deadline = time.monotonic() + 30
            while not output.read_text(encoding="utf-8") and process.poll() is None and time.monotonic() < deadline:
                time.sleep(0.1)
            self.assertIn("Valtrion dashboard: http://127.0.0.1:", output.read_text(encoding="utf-8"))
        finally:
            process.terminate()
            process.wait(timeout=30)


class StopTests(HomeCase):
    """A recorded process id may belong to another program by now, and that program must not be ended."""

    def setUp(self) -> None:
        super().setUp()
        self.other = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE)
        self.addCleanup(self.end_other)

    def end_other(self) -> None:
        self.other.stdin.close()
        self.other.wait(timeout=30)

    def stop(self) -> tuple[int, str]:
        out = io.StringIO()
        return dashboardcmd.stop_running(self.home, out), out.getvalue()

    def record(self, pid: int, port: int) -> Path:
        path = dashboardserver.state_path(self.home)
        path.write_text(json.dumps({"pid": pid, "port": port, "token": "t"}), encoding="utf-8")
        return path

    def test_a_program_that_took_over_the_id_is_left_alone(self) -> None:
        self.record(self.other.pid, 1)  # nothing listens on port 1
        code, text = self.stop()
        self.assertEqual(2, code)
        self.assertIn(f"Process {self.other.pid} was left alone", text)
        self.assertIsNone(self.other.poll())

    def test_another_dashboard_on_the_port_does_not_vouch_for_the_id(self) -> None:
        server, state = dashboardserver.start(self.home, port=47970, collector=dashboard.Collector(self.home, FakeProbe([])))
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.record(self.other.pid, state["port"])
        self.assertEqual(2, self.stop()[0])
        self.assertIsNone(self.other.poll())

    def test_the_record_of_a_gone_dashboard_is_removed(self) -> None:
        with mock.patch.object(core, "process_alive", return_value=False):
            path = self.record(self.other.pid, 1)
            self.assertEqual((0, "The dashboard is not running.\n"), self.stop())
        self.assertFalse(path.exists())


class PageTests(unittest.TestCase):
    def test_the_page_is_self_contained(self) -> None:
        html = dashboardpage.page()
        self.assertIn("<svg", html)
        self.assertNotRegex(html, r'(?:src|href|url\()\s*=?\s*["\']?https?://')
        self.assertNotIn("stylesheet", html)
        self.assertNotIn("innerHTML", html, "machine values must be put on the page as text")

    def test_the_page_opens_on_all_hosts_with_a_view_per_host(self) -> None:
        html = dashboardpage.page()
        self.assertIn("sel = 'all'", html)
        self.assertIn('id="view-all"', html)
        self.assertIn('id="view-host"', html)
        self.assertIn("All hosts", html)

    def test_the_tile_of_all_hosts_says_when_a_new_run_waits(self) -> None:
        tiles = dashboardpage.page().split("fill($('all-tiles')")[1].split("]);")[0]
        self.assertIn("${heldNote}", tiles)
        self.assertIn("busy === total || held.length > 0", tiles)

    def test_the_view_of_all_hosts_shows_and_counts_the_past_unity_runs(self) -> None:
        html = dashboardpage.page()
        view = html.split('<div id="view-all">')[1].split('<div id="view-host"')[0]
        self.assertIn('id="all-unity-runs"', view)
        stats = html.split("function hostStats")[1].split("\n}")[0]
        self.assertIn("runsOf(s).forEach((r) => count(", stats)
        self.assertIn("if (!UNFINISHED.includes(k))", stats, "a run that has not ended has no outcome")


if __name__ == "__main__":
    unittest.main()
