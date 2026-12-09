"""A checkout keeps its Git registration while it is in use (#182): Valtrion locks every registration it adds, unlocks it only when it
removes the checkout, logs what a prune took, and names a lost registration. Real git against a local repository."""

import os
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from valtrion import artifacts, gitworktree, lfs, workroot


def git(args, cwd):
    done = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, encoding="utf-8", check=True)
    return done.stdout.strip()


def git_call(folder, argv, _input):
    done = subprocess.run(["git", *argv], cwd=folder, capture_output=True)
    return done.returncode, done.stdout, done.stderr.decode("utf-8", "replace")


class WorktreeLockTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(folder.cleanup)
        base = Path(folder.name)
        self.source = base / "source"
        self.source.mkdir()
        git(["init", "-q", "-b", "main"], self.source)
        git(["config", "user.email", "t@example.com"], self.source)
        git(["config", "user.name", "T"], self.source)
        (self.source / "file.txt").write_text("one\n", encoding="utf-8")
        git(["add", "."], self.source)
        git(["commit", "-q", "-m", "one"], self.source)
        self.sha = git(["rev-parse", "HEAD"], self.source)
        self.roots = workroot.WorkRoots(base / "work")
        self.mirror = self.roots.mirror("proj")

    def checkout(self, job="job-1"):
        return workroot.add_checkout(self.roots, "proj", str(self.source), self.sha, job)

    def test_a_new_checkout_is_locked_with_valtrions_reason(self):
        registration = gitworktree.registration_of(self.checkout())
        self.assertIsNotNone(registration)
        self.assertEqual(gitworktree.LOCK_REASON, (registration / "locked").read_text(encoding="utf-8").strip())

    def test_a_prune_from_another_job_keeps_the_registration_of_a_checkout_that_is_in_use(self):
        first = self.checkout("job-1")
        moved = first.with_name("checkout-moved")
        os.rename(first, moved)  # what a removal in progress (the scratch tombstone rename) leaves for a moment
        second = self.checkout("job-2")
        workroot.cleanup_job(self.roots, "job-2")  # prunes every mirror
        os.rename(moved, first)
        self.assertEqual(self.sha, git(["rev-parse", "HEAD"], first), "the first checkout is still a Git working tree")
        self.assertFalse(second.exists())

    def test_without_the_lock_that_prune_would_have_taken_the_registration(self):
        first = self.checkout("job-1")
        registration = gitworktree.registration_of(first)
        gitworktree.unlock(registration)
        os.rename(first, first.with_name("checkout-moved"))
        workroot.prune_mirrors(self.roots)
        self.assertFalse(registration.exists())

    def test_removing_a_checkout_unlocks_and_prunes_its_registration(self):
        registration = gitworktree.registration_of(self.checkout())
        workroot.cleanup_job(self.roots, "job-1")
        self.assertFalse(registration.exists())
        self.assertNotIn("job-1", git(["worktree", "list"], self.mirror))

    def test_a_removal_that_fails_keeps_the_lock_with_the_files(self):
        registration = gitworktree.registration_of(self.checkout())
        with mock.patch.object(artifacts, "_remove", side_effect=OSError("a file is open")):
            with self.assertRaises(OSError):
                workroot.cleanup_job(self.roots, "job-1")
        self.assertTrue((registration / "locked").is_file())

    def test_the_sweep_unlocks_the_registrations_it_removes(self):
        path = self.checkout()
        registration = gitworktree.registration_of(path)
        old = time.time() - 10 * 24 * 3600
        for item in (path, *path.rglob("*")):
            os.utime(item, (old, old))
        os.utime(path.parent, (old, old))
        removed = workroot.sweep(self.roots, [], max_age_sec=3600)
        self.assertEqual([str(path.parent)], removed)
        self.assertFalse(registration.exists())

    def test_a_prune_that_removes_something_is_logged_with_its_caller(self):
        path = self.checkout()
        registration = gitworktree.registration_of(path)
        gitworktree.unlock(registration)
        os.rename(path, path.with_name("gone"))
        workroot.prune_mirrors(self.roots, caller="test caller")
        log = (self.roots.root / workroot.PRUNE_LOG).read_text(encoding="utf-8")
        self.assertIn("test caller", log)
        self.assertIn("proj.git", log)
        self.assertIn(registration.name, log)

    def test_a_quiet_prune_writes_no_log(self):
        self.checkout()
        workroot.prune_mirrors(self.roots, caller="quiet")
        self.assertFalse((self.roots.root / workroot.PRUNE_LOG).exists())

    def test_the_log_keeps_its_newest_half(self):
        log = self.roots.root / workroot.PRUNE_LOG
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text("old line\n" * (workroot.PRUNE_LOG_MAX_BYTES // 8), encoding="utf-8")
        workroot._prune_note(self.roots, "caller", self.mirror, "new line")
        text = log.read_text(encoding="utf-8")
        self.assertLess(len(text), workroot.PRUNE_LOG_MAX_BYTES)
        self.assertTrue(text.rstrip().endswith("new line"))

    def test_a_lock_of_a_checkout_that_is_gone_is_released_only_when_it_is_old(self):
        path = self.checkout()
        registration = gitworktree.registration_of(path)
        os.rename(path, path.with_name("gone"))
        self.assertEqual([], gitworktree.release_orphans(self.mirror))
        later = time.time() + gitworktree.ORPHAN_LOCK_SEC + 60
        self.assertEqual([registration.name], gitworktree.release_orphans(self.mirror, now=later))
        self.assertFalse((registration / "locked").exists())

    def test_an_old_lock_of_a_checkout_that_exists_is_kept(self):
        registration = gitworktree.registration_of(self.checkout())
        later = time.time() + 10 * gitworktree.ORPHAN_LOCK_SEC
        self.assertEqual([], gitworktree.release_orphans(self.mirror, now=later))
        self.assertTrue((registration / "locked").exists())

    def test_a_lock_with_another_reason_is_not_touched(self):
        registration = gitworktree.registration_of(self.checkout())
        (registration / "locked").write_text("kept by a person", encoding="utf-8")
        self.assertFalse(gitworktree.unlock(registration))
        self.assertTrue((registration / "locked").exists())

    def lose(self, path):
        registration = gitworktree.registration_of(path)
        gitworktree.unlock(registration)
        shutil.rmtree(registration)
        return registration

    def test_a_lost_registration_is_named(self):
        path = self.checkout()
        registration = self.lose(path)
        message = gitworktree.lost_registration(path)
        self.assertIsNotNone(message)
        self.assertIn("registration", message)
        self.assertIn(str(registration.parent.parent), message)

    def test_an_ordinary_repository_or_a_folder_without_git_has_no_lost_registration(self):
        self.assertIsNone(gitworktree.lost_registration(self.source))
        self.assertIsNone(gitworktree.lost_registration(self.roots.root))

    def test_a_checkout_with_its_registration_has_no_lost_registration(self):
        self.assertIsNone(gitworktree.lost_registration(self.checkout()))

    def test_the_lfs_preflight_names_the_lost_registration(self):
        path = self.checkout()
        self.lose(path)
        repository, problem = lfs.locate(path, git_call)
        self.assertIsNone(repository)
        self.assertIn("registration of this checkout is gone", problem)


if __name__ == "__main__":
    unittest.main()
