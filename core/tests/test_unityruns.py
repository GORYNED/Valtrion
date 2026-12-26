"""The files that say what each `valtrion unity run` does and how it ended."""
from __future__ import annotations

import json
import os
import shutil
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest import mock

from valtrion import constants, core, unityruns

DEAD_PID = 2 ** 22 + 12345


class UnityRunsCase(unittest.TestCase):
    def setUp(self) -> None:
        self.home = Path(tempfile.mkdtemp(prefix="valtrion-runs-"))
        self.addCleanup(shutil.rmtree, self.home, True)
        self.time = core.now()

    def record(self, session="unity-run-1", project="/work/MyGame"):
        return unityruns.Recorder(self.home, session, "Unity tests (EditMode)", Path(project), now=lambda: self.time)

    def overview(self, holders=(), limit=10):
        return unityruns.overview(self.home, self.time, holders, limit)

    def change(self, record, **values):
        document = json.loads(record.path.read_text(encoding="utf-8"))
        record.path.write_text(json.dumps({**document, **values}), encoding="utf-8")


class RecordTests(UnityRunsCase):
    def test_a_wait_grows_between_two_notices_and_names_its_holder_without_time_stamps(self):
        record = self.record()
        record.waiting("the Unity project", "unity-project:01 is leased by dev (session s1, pid 7, host h) since 2026-11-05T10:00:00.000Z, "
                                            "renewed 2026-11-05T10:00:00.000Z, ttl 120s: unit tests", 30)
        self.time += timedelta(seconds=10)
        run = self.overview()[0]
        self.assertEqual(("waiting", 40.0), (run["activity"], run["waiting"]["waitedSec"]))
        self.assertEqual("unity-project:01 is leased by dev (session s1, pid 7, host h): unit tests", run["waiting"]["holder"])
        record.went_on()
        self.assertEqual("starting", self.overview()[0]["activity"])

    def test_the_first_result_stays(self):
        record = self.record()
        record.unity_started()
        self.time += timedelta(seconds=90)
        record.end("FAIL", "2 tests failed", {"total": 5, "done": 5, "passed": 3, "failed": 2, "skipped": 0, "current": "", "utc": "x"})
        record.end("PASS", None)
        run = self.overview()[0]
        self.assertEqual(("ended", "FAIL", "2 tests failed", 90.0), (run["activity"], run["status"], run["reason"], run["unitySec"]))
        self.assertEqual({"total": 5, "done": 5, "passed": 3, "failed": 2, "skipped": 0, "current": ""}, run["tests"])

    def test_a_run_whose_process_is_gone_is_lost(self):
        self.change(self.record(), pid=DEAD_PID)
        self.assertEqual("lost", self.overview()[0]["activity"])

    def test_a_process_id_that_is_used_again_does_not_keep_a_run_alive(self):
        self.record()
        self.time += timedelta(seconds=unityruns.SILENT_SEC + 1)
        self.assertEqual("lost", self.overview()[0]["activity"])
        self.assertEqual("starting", self.overview({"unity-run-1"})[0]["activity"], "it holds a lease: it is there")

    def test_current_runs_come_first_and_the_limit_counts_the_others(self):
        for number in range(4):
            self.time += timedelta(seconds=1)
            self.record(f"ended-{number}").end("PASS", None)
        self.record("now")
        self.assertEqual(["now", "ended-3", "ended-2"], [run["session"] for run in self.overview(limit=2)])

    def test_two_runs_of_one_process_in_one_second_have_two_ids(self):
        first, second = self.record(), self.record()
        self.assertNotEqual(first.id, second.id)
        self.assertTrue(unityruns.is_run_id(first.id) and unityruns.is_run_id(second.id))

    def test_old_files_go_and_the_file_of_a_live_run_stays(self):
        live = self.record("live")
        with mock.patch.object(unityruns, "KEEP", 3):
            for number in range(5):
                self.time += timedelta(seconds=1)
                self.record(f"ended-{number}").end("PASS", None)
            unityruns.prune(self.home, 3)
        self.assertEqual(4, len(list((self.home / unityruns.FOLDER).glob("*.json"))))
        self.assertTrue(live.path.exists())

    def test_a_damaged_file_is_skipped(self):
        record = self.record()
        (record.path.parent / "unity-20260101-000000-1.json").write_text("{", encoding="utf-8")
        self.assertEqual([record.id], [run["id"] for run in self.overview()])


class StopTests(UnityRunsCase):
    def test_a_stop_is_a_request_that_the_run_answers(self):
        record = self.record()

        def run_ends(_):
            self.assertTrue(record.stop_requested())
            record.end(constants.CANCELLED, "stopped")

        answer, over = unityruns.stop(record.id, self.home, sleep=run_ends)
        self.assertEqual((True, "cancelled", "CANCELLED"), (over, answer["state"], answer["status"]))
        self.assertFalse(record.stop_requested(), "the request goes with the run")

    def test_a_run_that_does_not_answer_is_not_killed_and_said_so(self):
        record, clock = self.record(), iter(range(0, 1000, 20))
        with mock.patch.object(os, "kill", side_effect=lambda pid, number: self.assertEqual(0, number)):
            answer, over = unityruns.stop(record.id, self.home, sleep=lambda _: None, monotonic=lambda: float(next(clock)))
        self.assertFalse(over)
        self.assertIn("has not ended within 30 s", answer["note"])

    def test_a_lost_run_needs_no_stop(self):
        record = self.record()
        self.change(record, pid=DEAD_PID)
        answer, over = unityruns.stop(record.id, self.home)
        self.assertEqual((True, "lost"), (over, answer["state"]))
        self.assertFalse(record.stop_requested())

    def test_only_an_id_is_looked_up_never_a_path(self):
        for text in ("../jobs/x", "unity-1", "", "unity-20260101-000000-1/../x"):
            self.assertFalse(unityruns.is_run_id(text), text)
            with self.assertRaises(unityruns.RunError):
                unityruns.find(text, self.home)


if __name__ == "__main__":
    unittest.main()
