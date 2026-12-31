import contextlib
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from valtrion import boundedrun, constants, core, jobs, supervise
from valtrion.supervise import Watchdog

PYTHON = sys.executable


def sleeper(seconds: float) -> list[str]:
    return [PYTHON, "-c", f"import time; time.sleep({seconds})"]


@contextlib.contextmanager
def unkillable():
    """Every child survives `kill`, as a macOS process in uninterruptible sleep does until the kernel lets it go."""
    started: list[subprocess.Popen] = []
    original = subprocess.Popen.__init__

    def init(process, *args, **kwargs):
        original(process, *args, **kwargs)
        started.append(process)

    kill = subprocess.Popen.kill
    try:
        with mock.patch.object(subprocess.Popen, "__init__", init), mock.patch.object(subprocess.Popen, "kill", lambda process: None):
            yield started
    finally:
        for process in started:
            kill(process)
            process.wait(30)


class BoundedRunTests(unittest.TestCase):
    def setUp(self):
        for patcher in (mock.patch.object(boundedrun, "GRACE_SEC", 0.5), mock.patch.dict(boundedrun._stuck, clear=True)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_it_answers_as_subprocess_run_does(self):
        done = boundedrun.run([PYTHON, "-c", "import sys; print(sys.stdin.read())"], input="ok", capture_output=True, text=True, timeout=30)
        self.assertEqual((0, "ok\n", ""), (done.returncode, done.stdout, done.stderr))
        with self.assertRaises(OSError):
            boundedrun.run(["no-such-program-anywhere"], timeout=30)
        with self.assertRaises(subprocess.CalledProcessError):
            boundedrun.run([PYTHON, "-c", "raise SystemExit(3)"], check=True, timeout=30)
        with self.assertRaises(subprocess.TimeoutExpired) as raised:
            boundedrun.run([PYTHON, "-c", "import time; print('partial', flush=True); time.sleep(30)"], capture_output=True, timeout=10)
        self.assertIn(b"partial", raised.exception.stdout)
        self.assertEqual({}, boundedrun._stuck)  # a child that dies when killed is not left behind

    def test_a_stuck_command_in_one_folder_does_not_refuse_it_in_another(self):
        command = sleeper(3)
        with tempfile.TemporaryDirectory() as one, tempfile.TemporaryDirectory() as other:
            with unkillable() as children:
                for folder in (one, other):
                    with self.assertRaises(subprocess.TimeoutExpired):
                        boundedrun.run(command, cwd=folder, timeout=0.2)
                self.assertEqual(2, len(children))

    def test_a_child_that_does_not_die_when_killed_is_left_behind_and_tried_again_later(self):
        command = sleeper(60)
        with unkillable() as children:
            started = time.monotonic()
            with self.assertRaises(subprocess.TimeoutExpired):
                boundedrun.run(command, capture_output=True, timeout=0.5)
            self.assertLess(time.monotonic() - started, 10)
            with self.assertRaises(subprocess.TimeoutExpired):
                boundedrun.run(command, capture_output=True, timeout=0.5)
            self.assertEqual(1, len(children), "the same command was started while its stuck child is still there")
            with mock.patch.object(boundedrun, "RETRY_SEC", 0), self.assertRaises(subprocess.TimeoutExpired):
                boundedrun.run(command, capture_output=True, timeout=0.5)
            self.assertEqual(2, len(children))


@unittest.skipIf(os.name == "nt", "process groups and ps are POSIX")
class UnreadableProcessListTests(unittest.TestCase):
    """`ps` gives no answer: nothing is taken for empty or gone, and the step still ends."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        for patcher in (mock.patch.object(boundedrun, "GRACE_SEC", 0.5), mock.patch.object(supervise, "PS_TIMEOUT_SEC", 0.5),
                        mock.patch.dict(boundedrun._stuck, clear=True)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def fake_ps(self, body: str):
        script = self.folder / "ps"
        script.write_text(f"#!{PYTHON}\n{body}\n", encoding="utf-8")
        script.chmod(0o755)
        return mock.patch.dict(os.environ, {"PATH": f"{self.folder}{os.pathsep}{os.environ['PATH']}"})

    def test_a_listing_that_failed_or_is_empty_leaves_the_members_unknown(self):
        for body in ("raise SystemExit(1)", "pass"):
            with self.subTest(body=body), self.fake_ps(body):
                self.assertIsNone(supervise._group_has_members(os.getpgrp()))

    def test_a_child_left_by_an_ended_leader_is_still_killed(self):
        pid_file = self.folder / "child.pid"
        child = "import signal, time\nsignal.signal(signal.SIGTERM, signal.SIG_IGN)\nprint('up', flush=True)\ntime.sleep(60)"
        leader = ("import subprocess, sys\n"
                  f"child = subprocess.Popen([sys.executable, '-c', {child!r}], stdout=subprocess.PIPE)\n"
                  "child.stdout.readline()\n"
                  f"open({str(pid_file)!r}, 'w').write(str(child.pid))")
        process = subprocess.Popen([PYTHON, "-c", leader], start_new_session=True)
        process.wait(30)
        with self.fake_ps("raise SystemExit(1)"):
            tree = supervise.PosixTree(process, grace_sec=0.2)
            self.assertTrue(tree.alive())
            tree.kill()
        pid = int(pid_file.read_text())
        deadline = time.monotonic() + 10
        while core.process_alive(pid) and time.monotonic() < deadline:
            time.sleep(0.05)  # an orphan is reaped by whoever adopted it
        self.assertIn(self.state_of(pid), ("", "Z"))

    @staticmethod
    def state_of(pid: int) -> str:
        return subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True, check=False).stdout.strip()[:1]

    def test_a_step_still_ends_with_its_result_while_ps_is_stuck(self):
        code = "import subprocess, sys\nsubprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])"
        real = subprocess.Popen.kill

        def kill(process):
            if process.args[0] != "ps":
                real(process)

        with self.fake_ps("import time; time.sleep(20)"), mock.patch.object(subprocess.Popen, "kill", kill):
            started = time.monotonic()
            result = supervise.supervise(
                [PYTHON, "-c", code], Watchdog(timeout_sec=30, stall_sec=30, poll_sec=0.05), self.folder / "step.log")
        for children in boundedrun._stuck.values():
            for _, process in children:
                real(process)
                process.wait(30)
        self.assertEqual(constants.PASS, result.status)
        self.assertLess(time.monotonic() - started, 15)

    def test_cancel_does_not_close_a_job_whose_runner_cannot_be_checked(self):
        runner = subprocess.Popen(sleeper(60))
        self.addCleanup(runner.wait)
        self.addCleanup(runner.kill)
        core.atomic_write_json(self.folder / "runner.json", {"pid": runner.pid, "token": "recorded"})
        core.atomic_write_json(self.folder / "job.json", {"jobId": "j1", "state": "running", "pid": runner.pid})
        with mock.patch.object(core, "process_start_token", return_value=None), \
                mock.patch.object(jobs, "_close_orphaned") as close:
            result = jobs.cancel_job(self.folder, grace_sec=0.3)
        self.assertEqual("running", result["state"], result)
        self.assertIsNone(runner.poll())
        close.assert_not_called()
        self.assertTrue((self.folder / jobs.JobStore(self.folder).cancel.name).exists())

    def test_a_runner_without_a_recorded_start_time_is_unknown_only_while_it_updates_its_job(self):
        core.atomic_write_json(self.folder / "runner.json", {"pid": os.getpid(), "token": None})
        store = jobs.JobStore(self.folder)
        core.atomic_write_json(self.folder / "job.json", {"updatedUtc": core.utc_now()})
        self.assertIsNone(jobs._runner_is_ours(store, os.getpid()))
        core.atomic_write_json(self.folder / "job.json", {"updatedUtc": "2000-01-01T00:00:00Z"})
        self.assertFalse(jobs._runner_is_ours(store, os.getpid()))


if __name__ == "__main__":
    unittest.main()
