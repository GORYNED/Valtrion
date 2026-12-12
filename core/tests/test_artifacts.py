import os
import tempfile
import time
import unittest
from unittest import mock
from datetime import timedelta
from pathlib import Path

from valtrion import artifacts, constants, core
from valtrion.artifacts import RunLayout


class CleanupTests(unittest.TestCase):
    def setUp(self):
        self._folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._folder.cleanup)
        self.base = Path(self._folder.name)
        self.root = self.base / "artifacts"
        self.layout = RunLayout(self.root, "proj", "abcd1234", "run-1")
        self.layout.directory.mkdir(parents=True)

    def make(self, relative: str, content: str = "x") -> Path:
        path = self.base / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return path

    def save_results(self):
        core.atomic_write_json(self.layout.result, {"status": "PASS"})
        self.layout.console.write_text("log", encoding="utf-8")

    def test_removes_only_what_the_run_registered_after_results_are_saved(self):
        export = self.make("export/build.bin").parent
        other = self.make("other/keep.txt").parent
        artifacts.register_temp(self.layout, export)
        self.save_results()
        report = artifacts.cleanup_run(self.layout)
        self.assertEqual((str(export.resolve()),), report.removed)
        self.assertFalse(export.exists())
        self.assertTrue(other.exists())
        self.assertTrue(self.layout.result.exists())
        self.assertTrue(self.layout.console.exists())

    def test_nothing_is_removed_before_the_results_are_saved(self):
        export = self.make("export/build.bin").parent
        artifacts.register_temp(self.layout, export)
        report = artifacts.cleanup_run(self.layout)
        self.assertIn("not saved", report.skipped_reason)
        self.assertTrue(export.exists())

    def test_cleanup_after_a_failure_once_results_exist(self):
        export = self.make("export/x").parent
        artifacts.register_temp(self.layout, export)
        core.atomic_write_json(self.layout.result, {"status": "FAIL"})
        self.assertFalse(artifacts.cleanup_run(self.layout, status=constants.FAIL).skipped_reason)
        self.assertFalse(export.exists())

    def test_never_removes_a_baseline_or_anything_around_it(self):
        baselines = self.make("repo-validation/baselines/plan/ipad.json").parent.parent
        artifacts.register_temp(self.layout, baselines)  # a parent of a protected path
        artifacts.register_temp(self.layout, baselines / "plan")  # a parent of the baseline file
        artifacts.register_temp(self.layout, baselines / "plan" / "ipad.json")  # the baseline itself
        self.save_results()
        report = artifacts.cleanup_run(self.layout, protected=[baselines / "plan" / "ipad.json"])
        self.assertEqual((), report.removed)
        self.assertEqual(3, len(report.kept))
        self.assertTrue((baselines / "plan" / "ipad.json").exists())

    def test_never_removes_a_working_copy_the_artifacts_root_or_the_run_results(self):
        worktree = self.base / "other-worktree"
        (worktree / ".git").mkdir(parents=True)
        (worktree / "file.cs").write_text("x", encoding="utf-8")
        self.save_results()
        for path in (worktree, self.root, self.layout.result, self.layout.directory, Path(self.base.anchor), Path.home()):
            artifacts.register_temp(self.layout, path)
        report = artifacts.cleanup_run(self.layout)
        self.assertEqual((), report.removed, report.kept)
        self.assertTrue((worktree / "file.cs").exists())
        self.assertTrue(self.layout.result.exists())

    def test_a_retained_run_keeps_everything(self):
        export = self.make("export/x").parent
        artifacts.register_temp(self.layout, export)
        self.save_results()
        artifacts.mark_retained(self.layout.directory)
        artifacts.register_temp(self.layout, self.layout.directory / "scratch")
        report = artifacts.cleanup_run(self.layout)
        self.assertIn(str(export.resolve()), report.removed)  # outside the run folder: still the run's own temporary
        self.assertTrue(self.layout.result.exists())

    def test_a_read_only_temp_tree_is_removed(self):
        export = self.make("export/ro.bin")
        os.chmod(export, 0o444)
        artifacts.register_temp(self.layout, export.parent)
        self.save_results()
        artifacts.cleanup_run(self.layout)
        self.assertFalse(export.parent.exists())


class GcTests(unittest.TestCase):
    def setUp(self):
        self._folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._folder.cleanup)
        self.root = Path(self._folder.name) / "artifacts"

    def run_folder(self, project, sha, run, age_days, state="finished"):
        layout = RunLayout(self.root, project, sha, run)
        layout.directory.mkdir(parents=True)
        core.atomic_write_json(layout.job_json, {"state": state})
        layout.result.write_text("{}", encoding="utf-8")
        stamp = time.time() - age_days * 86400
        for path in (layout.job_json, layout.result, layout.directory):
            os.utime(path, (stamp, stamp))
        return layout.directory

    def test_removes_old_runs_only_and_tidies_empty_parents(self):
        old = self.run_folder("p", "aaaa0000", "old", 40)
        new = self.run_folder("p", "bbbb0000", "new", 1)
        gone = self.run_folder("q", "cccc0000", "ancient", 90)
        report = artifacts.gc(self.root, 30)
        self.assertEqual({str(old), str(gone)}, set(report.removed))
        self.assertFalse(old.exists())
        self.assertFalse((self.root / "q").exists())
        self.assertTrue(new.exists())

    def test_never_removes_active_retained_or_protected_runs_and_dry_run_removes_nothing(self):
        active = self.run_folder("p", "aaaa0000", "active", 99, state="running")
        retained = self.run_folder("p", "aaaa0000", "keep", 99)
        artifacts.mark_retained(retained)
        protected = self.run_folder("p", "aaaa0000", "baseline-source", 99)
        stranger = self.root / "p" / "aaaa0000" / "not-a-run"
        stranger.mkdir()
        (stranger / "user.txt").write_text("user data", encoding="utf-8")
        report = artifacts.gc(self.root, 30, protected=[protected])
        self.assertEqual((), report.removed)
        for path in (active, retained, protected, stranger / "user.txt"):
            self.assertTrue(path.exists(), path)
        dry = self.run_folder("p", "dddd0000", "dry", 99)
        self.assertEqual((str(dry),), artifacts.gc(self.root, 30, dry_run=True, protected=[protected]).removed)
        self.assertTrue(dry.exists())

    def test_a_run_left_running_by_a_runner_that_is_gone_is_removed_but_a_starting_one_is_kept(self):
        dead_pid = 2 ** 22 + 12345  # not a live process
        stale = self.run_folder("p", "aaaa0000", "stale", 99, state="running")
        fresh = self.run_folder("p", "aaaa0000", "fresh", 99, state="running")
        for folder, updated in ((stale, core.format_utc(core.now() - timedelta(days=30))), (fresh, core.utc_now())):
            core.atomic_write_json(folder / "job.json", {"state": "running", "pid": dead_pid, "updatedUtc": updated})
            for path in (folder / "job.json", folder):  # rewriting job.json made both new again
                os.utime(path, (time.time() - 99 * 86400,) * 2)
        report = artifacts.gc(self.root, 30)
        self.assertEqual((str(stale),), report.removed)
        self.assertFalse(stale.exists())
        self.assertTrue(fresh.exists(), "a job updated moments ago may still be starting")

    def sized_run(self, run, age_days, size, tag=None):
        folder = self.run_folder("p", "aaaa0000", run, age_days)
        (folder / "data.bin").write_bytes(b"x" * size)
        if tag is not None:
            core.atomic_write_json(folder / "spec.json", {"ownerTag": tag})
        stamp = time.time() - age_days * 86400
        for path in (folder / "data.bin", folder / "job.json", folder / "result.json", folder / "spec.json", folder):
            if path.exists():
                os.utime(path, (stamp, stamp))
        return folder

    def test_the_size_limit_removes_the_oldest_young_runs_until_the_rest_fit(self):
        oldest, middle, newest = (self.sized_run("r1", 3, 1000), self.sized_run("r2", 2, 1000), self.sized_run("r3", 1, 1000))
        report = artifacts.gc(self.root, 30, max_bytes=2500)
        self.assertEqual((str(oldest),), report.removed)
        self.assertTrue(middle.exists() and newest.exists())
        self.assertEqual((), artifacts.gc(self.root, 30, max_bytes=10 ** 9).removed)

    def test_the_size_limit_never_takes_a_protected_or_active_run(self):
        active = self.run_folder("p", "aaaa0000", "active", 3, state="running")
        (active / "data.bin").write_bytes(b"x" * 5000)
        protected = self.sized_run("prot", 3, 5000)
        removed = artifacts.gc(self.root, 30, protected=[protected], max_bytes=1).removed
        self.assertEqual((), removed)
        self.assertTrue(active.exists() and protected.exists())

    def test_an_owner_tag_removes_that_owners_runs_of_any_age_and_no_others(self):
        mine = self.sized_run("mine", 0.01, 10, tag="session-a")
        other = self.sized_run("other", 90, 10, tag="session-b")
        untagged = self.sized_run("none", 90, 10)
        report = artifacts.gc(self.root, 30, owner_tag="session-a")
        self.assertEqual((str(mine),), report.removed)
        self.assertTrue(other.exists() and untagged.exists())

    def test_gc_if_due_runs_once_per_interval_and_leaves_a_stamp(self):
        old = self.sized_run("old", 40, 10)
        first = artifacts.gc_if_due(self.root, 30, clock=lambda: time.time())
        self.assertEqual((str(old),), first.removed)
        again = self.sized_run("older", 50, 10)
        self.assertIsNone(artifacts.gc_if_due(self.root, 30), "an hour has not passed")
        self.assertTrue(again.exists())
        later = artifacts.gc_if_due(self.root, 30, clock=lambda: time.time() + 2 * 3600)
        self.assertEqual((str(again),), later.removed)

    def test_a_run_that_cannot_be_removed_is_kept_and_named_and_the_rest_still_go(self):
        stuck = self.run_folder("p", "aaaa0000", "stuck", 99)
        free = self.run_folder("p", "aaaa0000", "free", 99)
        real = artifacts._remove

        def refuse(path):
            if Path(path) == stuck:
                raise PermissionError(5, "Access is denied")
            real(path)
        with mock.patch.object(artifacts, "_remove", refuse):
            report = artifacts.gc(self.root, 30)
        self.assertEqual((str(free),), report.removed)
        self.assertEqual(str(stuck), report.kept[0][0])
        self.assertIn("could not be removed", report.kept[0][1])

    def test_only_the_three_level_layout_is_considered(self):
        loose = self.root / "stray"
        loose.mkdir(parents=True)
        (loose / "job.json").write_text("{}", encoding="utf-8")
        deep = self.root / "p" / "aaaa0000" / "r" / "nested" / "sub"
        deep.mkdir(parents=True)
        (deep.parent / "job.json").write_text("{}", encoding="utf-8")
        artifacts.gc(self.root, 0)
        self.assertTrue((loose / "job.json").exists())

    def test_negative_keep_days_is_refused(self):
        with self.assertRaises(ValueError):
            artifacts.gc(self.root, -1)


if __name__ == "__main__":
    unittest.main()
