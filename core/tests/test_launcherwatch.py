"""A `unity run` ends when the process that launched it is gone (#183): finding the launcher, watching it, and the run's reaction."""

import os
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from valtrion import constants, launcherwatch

from .test_unity_run import UnityRunTestCase

CORE_ROOT = str(Path(__file__).resolve().parent.parent)


def chain(*names):
    """A snapshot of one chain of processes: pid 1 is the oldest, the last is the one that watches."""
    return {index + 1: (index, name) for index, name in enumerate(names)}


class FindLauncherTests(unittest.TestCase):
    def test_the_launcher_is_the_first_ancestor_that_is_not_how_valtrion_was_started(self):
        snapshot = chain("explorer.exe", "env.exe", "valtrion.exe", "python.exe", "python.exe")
        self.assertEqual(2, launcherwatch.find_launcher(snapshot, 5))

    def test_a_direct_launcher_is_found(self):
        self.assertEqual(2, launcherwatch.find_launcher(chain("explorer.exe", "powershell.exe", "python.exe"), 3))

    def test_without_a_known_parent_or_with_only_shims_there_is_no_launcher(self):
        self.assertIsNone(launcherwatch.find_launcher({7: (99, "python.exe")}, 7))
        self.assertIsNone(launcherwatch.find_launcher(chain("python.exe", "valtrion.exe", "python.exe"), 3))
        self.assertIsNone(launcherwatch.find_launcher({}, 7))

    def test_a_loop_in_the_snapshot_ends(self):
        self.assertIsNone(launcherwatch.find_launcher({1: (2, "python.exe"), 2: (1, "python.exe")}, 1))

    def test_the_names_that_count_as_shims_can_be_changed(self):
        self.assertEqual(1, launcherwatch.find_launcher(chain("python.exe", "python.exe"), 2, shims=frozenset()))


class FakeHandle:
    def __init__(self, ends_after):
        self.polls = 0
        self.ends_after = ends_after
        self.closed = False

    def ended(self):
        self.polls += 1
        return self.polls > self.ends_after

    def close(self):
        self.closed = True


class WatchTests(unittest.TestCase):
    def watch(self, handle, snapshot=None, stop=None, **options):
        said, notes = [], []
        stop = stop or threading.Event()
        result = launcherwatch.watch(stop, said.append, notes.append, pid=4, poll_sec=0.01,
                                     snapshot=lambda: snapshot or chain("explorer.exe", "env.exe", "valtrion.exe", "python.exe"),
                                     opener=lambda pid: handle, **options)
        return result, said, notes

    def test_the_end_of_the_launcher_is_reported_once(self):
        handle = FakeHandle(ends_after=3)
        result, said, notes = self.watch(handle)
        self.assertTrue(result)
        self.assertEqual(1, len(said))
        self.assertIn("env.exe", said[0])
        self.assertIn("has ended", said[0])
        self.assertIn("--no-watch-launcher", notes[0])
        self.assertTrue(handle.closed)

    def test_a_launcher_that_lives_is_left_alone_until_the_run_stops_watching(self):
        handle = FakeHandle(ends_after=10 ** 9)
        stop = threading.Event()
        threading.Timer(0.1, stop.set).start()
        result, said, _ = self.watch(handle, stop=stop)
        self.assertTrue(result)
        self.assertEqual([], said)
        self.assertTrue(handle.closed)

    def test_no_launcher_means_nothing_is_watched(self):
        result, said, notes = self.watch(FakeHandle(0), snapshot={4: (99, "python.exe")})
        self.assertEqual((False, [], []), (result, said, notes))

    def test_a_launcher_that_cannot_be_opened_means_nothing_is_watched(self):
        def refuse(pid):
            raise OSError("access denied")

        said = []
        result = launcherwatch.watch(threading.Event(), said.append, pid=4, poll_sec=0.01,
                                     snapshot=lambda: chain("explorer.exe", "env.exe", "valtrion.exe", "python.exe"), opener=refuse)
        self.assertFalse(result)
        self.assertEqual([], said)


@unittest.skipUnless(os.name == "nt", "the launcher is only watched on Windows")
class WindowsTests(unittest.TestCase):
    CHILD = ("import sys, threading\n"
             f"sys.path.insert(0, {CORE_ROOT!r})\n"
             "from valtrion import launcherwatch\n"
             "marker = sys.argv[1]\n"
             "def ended(text):\n"
             "    open(marker, 'w').write(text)\n"
             "launcherwatch.watch(threading.Event(), ended, poll_sec=0.1, shims=frozenset())\n")

    def test_a_killed_launcher_is_noticed_by_the_process_it_started(self):
        import tempfile

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
            marker = Path(folder) / "ended.txt"
            starter = ("import subprocess, sys, time\n"
                       f"subprocess.Popen([sys.executable, '-c', {self.CHILD!r}, {str(marker)!r}])\n"
                       "time.sleep(120)\n")
            launcher = subprocess.Popen([sys.executable, "-c", starter])
            try:
                time.sleep(2.0)  # the child is up and has found its launcher
                self.assertFalse(marker.exists())
                launcher.kill()  # TerminateProcess: nothing is delivered to the child
                deadline = time.monotonic() + 20
                while not marker.exists() and time.monotonic() < deadline:
                    time.sleep(0.2)
                self.assertTrue(marker.exists(), "the child did not notice that its launcher was gone")
                self.assertIn("has ended", marker.read_text(encoding="utf-8"))
            finally:
                launcher.kill()
                launcher.wait()

    def test_the_toolhelp_snapshot_knows_this_process_and_its_parent(self):
        snapshot = launcherwatch.snapshot_windows()
        self.assertIn(os.getpid(), snapshot)
        self.assertIn(snapshot[os.getpid()][0], snapshot)


class RunTests(UnityRunTestCase):
    @unittest.skipUnless(os.name == "nt", "the launcher is only watched on Windows")
    def test_the_end_of_the_launcher_stops_the_run_and_gives_the_leases_back(self):
        def watch(stop, ended, note=None, **_):
            time.sleep(0.5)
            ended("the launcher of this run (env.exe, process 1) has ended")
            return True

        started = time.monotonic()
        with mock.patch.object(launcherwatch, "watch", side_effect=watch):
            code, lines, err = self.unity("--sleep", "60", watch_launcher=True)
        self.assertLess(time.monotonic() - started, 30)
        self.assertEqual((constants.EXIT_BLOCKED, "STATUS CANCELLED"), (code, lines[-1]), lines)
        self.assertIn("launcher of this run", err)
        self.assertNoLeases()

    def test_the_launcher_is_not_watched_unless_asked_or_with_a_lifeline(self):
        with mock.patch.object(launcherwatch, "watch") as watch:
            code, lines, _ = self.unity()
        self.assertEqual("STATUS PASS", lines[-1])
        watch.assert_not_called()


if __name__ == "__main__":
    unittest.main()
