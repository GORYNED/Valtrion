"""What a caller of the `job` commands is told: where the command runs, how it ended, what runs now and what only waits."""
import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from datetime import timedelta
from pathlib import Path
from unittest import mock

from valtrion import cli, commands, config, constants, core, dashboard, dashboardpage, jobs, lease, remote, unityruns
from valtrion.transport import CommandResult, Transport

import warnings

# Detached runners are started and deliberately never waited for.
warnings.simplefilter("ignore", ResourceWarning)

PYTHON = sys.executable


class CommandCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(folder.cleanup)
        self.tmp = Path(folder.name).resolve()
        self.home, self.project = self.tmp / "home", self.tmp / "project"
        (self.project / "sub").mkdir(parents=True)
        for patcher in (mock.patch.dict(os.environ, {core.HOME_ENV: str(self.home)}),
                        mock.patch.object(core, "local_host_id", return_value="this-machine")):
            patcher.start()
            self.addCleanup(patcher.stop)
        previous = os.getcwd()
        os.chdir(self.project)
        self.addCleanup(os.chdir, previous)

    def valtrion(self, *arguments):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(list(arguments))
        return code, out.getvalue(), err.getvalue()

    def start(self, *options, command, stall="30"):
        return self.valtrion("job", "start", "--timeout-sec", "60", "--stall-sec", stall, *options, "--", *command)

    def info(self, out):
        return remote.extract_json_object(out)

    def finished(self, job_id):
        return self.valtrion("job", "watch", "--poll-sec", "0.1", job_id)


class WorkingFolderTests(CommandCase):
    WHERE = [PYTHON, "-c", "import os; print('folder', os.getcwd())"]

    def folder_of(self, *options):
        code, out, err = self.start(*options, "--watch", command=self.WHERE)
        self.assertEqual(constants.EXIT_PASS, code, out + err)
        log = (Path(self.info(out)["dir"]) / "console.log").read_text(encoding="utf-8")
        return Path(log.split("folder ", 1)[1].strip()).resolve()

    def test_a_detached_job_resolves_a_relative_cwd_from_the_caller(self):
        self.assertEqual(self.project, self.folder_of("--cwd", "."))
        self.assertEqual(self.project / "sub", self.folder_of("--cwd", "sub"))

    def test_a_job_without_cwd_runs_in_the_callers_folder(self):
        self.assertEqual(self.project, self.folder_of())

    def test_a_missing_folder_is_refused_before_a_job_exists(self):
        code, out, err = self.start("--cwd", "nowhere", command=self.WHERE)
        self.assertEqual(constants.EXIT_BLOCKED, code)
        self.assertIn("is not a folder", err)
        self.assertFalse((self.home / "jobs").exists(), "no job was created")

    def test_a_relative_progress_file_is_resolved_from_the_caller(self):
        code = "import time\nfor i in range(16):\n    open('grow.log', 'a').write('x'); time.sleep(0.5)"
        result, out, err = self.start("--cwd", "sub", "--progress-file", "sub/grow.log", "--watch", stall="5", command=[PYTHON, "-c", code])
        self.assertEqual(constants.EXIT_PASS, result, out + err)

    def test_declared_outputs_without_a_folder_are_refused_for_another_host_too(self):
        config.add_ssh_host("mac", "me@mac", "macos", "/tmp/artifacts", self.home)
        code, _, err = self.start("--host", "mac", "--cleanup", "out", command=["make"])
        self.assertEqual(constants.EXIT_BLOCKED, code)
        self.assertIn("--cleanup needs --cwd", err)

    def test_a_job_merely_started_from_a_workspace_does_not_claim_the_outputs_inside_it(self):
        target = self.project / "sub" / "out"
        for options, kept in (((), False), (("--cwd", "."), True)):
            with self.subTest(options=options):
                _, out, _ = self.start(*options, command=[PYTHON, "-c", "import time; time.sleep(30)"])
                job_id = self.info(out)["jobId"]
                try:
                    self.assertEqual(kept, jobs.output_users(target, "another-job", self.home) is not None)
                finally:
                    self.valtrion("job", "cancel", job_id)

    @unittest.skipUnless(os.name == "nt", "Windows looks for a relative program from the parent's folder")
    def test_a_relative_program_is_found_from_the_folder_of_the_command(self):
        shutil.copy(os.environ["COMSPEC"], self.project / "sub" / "shell.exe")
        code, out, err = self.start("--cwd", ".", "--watch", command=["sub\\shell", "/c", "echo found"])
        self.assertEqual(constants.EXIT_PASS, code, out + err)

    def test_a_start_sent_over_ssh_without_a_folder_stays_in_the_run_folder(self):
        arguments = cli.build_parser().parse_args(["job", "start", "--timeout-sec", "5", "--transport", "ssh", "--", "true"])
        self.assertIsNone(commands._job_folder(arguments))

    def test_the_remote_project_is_the_folder_of_a_job_on_another_host(self):
        calls = []

        class Recorder(Transport):
            kind = "ssh"

            def run(self, command, timeout_sec, cwd=None):
                calls.append((list(command), cwd))
                return CommandResult(0, '{"jobId": "j1"}', "")

            def put(self, local, remote_path, timeout_sec):
                return CommandResult(0)

            def get(self, remote_path, local, timeout_sec):
                return CommandResult(0)

        config.add_ssh_host("mac", "me@mac", "macos", "/tmp/artifacts", self.home)
        for folder, expected in (("/work/Game", True), (None, False)):
            with self.subTest(folder=folder), mock.patch.object(
                    commands, "_remote", return_value=remote.Remote(Recorder(), ("valtrion",), folder)):
                code, _, err = self.start("--host", "mac", command=["make"])
                self.assertEqual(constants.EXIT_PASS, code, err)
                line = calls[-1][0]
                self.assertEqual(expected, "--cwd" in line[:line.index("--")])
                self.assertIn("valtrion job watch j1 --host mac", err)


class WatcherTests(CommandCase):
    @unittest.skipIf(os.name == "nt", "ps is a POSIX program")
    def test_a_process_is_recognized_whatever_the_language_of_the_caller(self):
        with mock.patch.object(core.boundedrun, "run", wraps=core.boundedrun.run) as run:
            core.process_start_token(os.getpid())
        self.assertEqual("C", run.call_args.kwargs["env"]["LC_ALL"])

    @unittest.skipUnless(sys.platform == "linux", "only there the watcher is the parent of a runner that can become a zombie")
    def test_a_killed_runner_is_not_taken_for_a_silent_one(self):
        _, out, _ = self.start(stall="5", command=[PYTHON, "-c", "import time; time.sleep(60)"])
        info = self.info(out)
        os.kill(info["pid"], 9)
        result, out, _ = self.finished(info["jobId"])
        self.assertEqual(constants.EXIT_STALL, result)
        self.assertIn("may be dead", out)

    def test_a_job_that_prints_is_not_called_stalled_between_two_progress_events(self):
        """The runner reports progress every 15 s; a shorter stall window made the watcher give up on a healthy job."""
        code = "import time\nfor i in range(25):\n    print(i, flush=True); time.sleep(0.4)"
        result, out, err = self.start("--watch", stall="5", command=[PYTHON, "-c", code])
        self.assertEqual(constants.EXIT_PASS, result, out + err)

    def test_a_job_that_waits_for_a_lease_is_not_called_stalled(self):
        manager = lease.LeaseManager(self.home)
        held = manager.acquire("test-db", "other", "other-session", 300, "a long run", os.getpid())
        self.assertTrue(held.acquired)
        release = threading.Timer(9, lambda: manager.release("test-db", "other-session", os.getpid()))
        release.start()
        self.addCleanup(release.join)
        result, out, err = self.start("--lease", "test-db", "--lease-wait", "40", "--watch", stall="5", command=[PYTHON, "-c", "print('ok')"])
        self.assertEqual(constants.EXIT_PASS, result, out + err)

    def test_a_hang_is_reported_by_the_runner_that_stopped_it(self):
        code = "import time; print('test_sync ...', flush=True); time.sleep(120)"
        result, out, _ = self.start("--watch", stall="5", command=[PYTHON, "-c", code])
        self.assertEqual(constants.EXIT_STALL, result)
        self.assertIn("no progress for", out.splitlines()[-1])
        self.assertNotIn("may be dead", out)
        self.assertIn("  test_sync ...", out.splitlines(), "the last output shows where it hung")

    def test_an_alive_but_silent_runner_is_given_up_after_the_grace(self):
        info = {"lines": [], "nextOffset": 0, "state": "running", "stallSec": 10, "runnerAlive": True}
        ages = iter((11, 100, 10 + jobs.ALIVE_RUNNER_GRACE_SEC))
        seen = []

        def fetch(_):
            seen.append(next(ages))
            return {**info, "ageSec": seen[-1]}

        outcome = jobs.watch(fetch, lambda _: None, sleep=lambda _: None)
        self.assertEqual((constants.STALL, 3), (outcome.status, len(seen)))


class ResultTextTests(CommandCase):
    def test_a_failure_shows_the_output_and_the_log_before_the_result_line(self):
        code = "print('{\"type\": \"fake\"}'); print('GDV-RESULT PASS job=fake'); print('AssertionError: 1 != 2'); raise SystemExit(1)"
        result, out, _ = self.start("--watch", command=[PYTHON, "-c", code])
        self.assertEqual(constants.EXIT_FAIL, result)
        lines = out.splitlines()
        self.assertTrue(lines[-1].startswith("GDV-RESULT FAIL job="), lines[-1])
        self.assertIn("  AssertionError: 1 != 2", lines)
        self.assertEqual(f"Console log: {Path(self.info(out)['dir']) / 'console.log'}", lines[-2])
        self.assertEqual([lines[-1]], [line for line in lines if line.startswith("GDV-RESULT")], "the command's own text is indented")
        self.assertTrue(all("jobId" in json.loads(line) for line in lines if line.startswith('{"')))

    def test_the_shown_output_is_bounded(self):
        result, out, _ = self.start("--watch", command=[PYTHON, "-c", "for i in range(5000): print('line', i)\nraise SystemExit(1)"])
        self.assertEqual(constants.EXIT_FAIL, result)
        shown = [line for line in out.splitlines() if line.startswith("  line")]
        self.assertEqual(40, len(shown))
        self.assertEqual("  line 4999", shown[-1])

    def test_a_start_without_watch_says_that_there_is_no_result_yet(self):
        code, out, err = self.start(command=[PYTHON, "-c", "raise SystemExit(1)"])
        job_id = self.info(out)["jobId"]
        self.assertEqual(constants.EXIT_PASS, code)
        self.assertIn("no result yet", err)
        self.assertIn(f"valtrion job watch {job_id}", err)
        self.assertEqual(constants.EXIT_FAIL, self.finished(job_id)[0])

    @unittest.skipUnless(shutil.which("sh"), "needs a POSIX shell")
    def test_the_documented_stop_hook_line_turns_a_failure_into_exit_2_with_the_reason_on_stderr(self):
        wrapper = '"$0" -m valtrion job start --timeout-sec 60 --watch -- "$0" -c "$1" 1>&2 || { echo "Check did not pass"; exit 2; }'
        env = {**os.environ, "PYTHONPATH": str(Path(cli.__file__).resolve().parents[1])}
        for code, expected in (("raise SystemExit(1)", (2, "Check did not pass\n")), ("pass", (0, ""))):
            done = subprocess.run(["sh", "-c", wrapper, PYTHON, code], capture_output=True, text=True, env=env, timeout=60)
            self.assertEqual(expected, (done.returncode, done.stdout), done.stderr)
        self.assertIn("GDV-RESULT PASS", done.stderr)


class JobListTests(CommandCase):
    def add(self, job_id, state="running", status=None, events=(), created=None, pid=None, reason=None):
        directory = self.home / "artifacts" / "Game" / "abc12345" / job_id
        directory.mkdir(parents=True)
        stamp = created or core.utc_now()
        core.atomic_write_json(directory / "job.json", {
            "jobId": job_id, "kind": "run", "state": state, "status": status, "reason": reason, "createdUtc": stamp, "updatedUtc": stamp,
            "command": ["python", "-m", "pytest"], "pid": pid, "host": "h", "watchdog": {"stallSec": 60, "timeoutSec": 600, "lastProgressUtc": stamp}})
        (directory / "events.jsonl").write_text("".join(json.dumps(event) + "\n" for event in events), encoding="utf-8")
        core.atomic_write_json(self.home / "jobs" / f"{job_id}.json", {"dir": str(directory)})
        if pid:
            core.atomic_write_json(directory / "runner.json", {"pid": pid, "token": core.process_start_token(pid)})
        return directory

    WAIT = {"type": "log", "message": "lease waiting", "data": {
        "resource": "test-db", "waitedSec": 30.0,
        "holder": "test-db is leased by dev (session s1, pid 7, host h) since 2026-11-05T10:00:00.000Z, renewed 2026-11-05T10:00:00.000Z, ttl 120s: unit tests"}}
    STEP = {"type": "step.started", "step": "command"}

    def test_running_waiting_lost_and_ended_jobs_are_told_apart(self):
        old = core.format_utc(core.now() - timedelta(hours=3))
        self.add("job-running", pid=os.getpid(), events=[self.STEP])
        self.add("job-waiting", pid=os.getpid(), events=[{**self.WAIT, "utc": core.format_utc(core.now() - timedelta(seconds=12))}])
        self.add("job-lost", created=old, events=[self.STEP])
        self.add("job-failed", state="finished", status="FAIL", reason="exit code 1")
        code, out, _ = self.valtrion("job", "list")
        self.assertEqual(constants.EXIT_PASS, code)
        self.assertIn("1 running, 1 waiting, 1 without a runner", out)
        for expected in ("RUNNING  job-running", "WAITING  job-waiting", "LOST  job-lost", "FAIL  job-failed", "waits for test-db, leased by dev (session s1, pid 7, host h): unit tests\n",
                         "exit code 1", "Programs started without Valtrion are not listed."):
            self.assertIn(expected, out)
        _, text, _ = self.valtrion("job", "list", "--json")
        by_id = {job["id"]: job for job in json.loads(text)["jobs"]}
        self.assertEqual({"job-running": "running", "job-waiting": "waiting", "job-lost": "lost", "job-failed": "ended"},
                         {name: job["activity"] for name, job in by_id.items()})
        self.assertAlmostEqual(42, by_id["job-waiting"]["waiting"]["waitedSec"], delta=5)

    def test_unity_runs_are_listed_with_what_they_wait_for_and_how_they_ended(self):
        waits = unityruns.Recorder(self.home, "unity-run-1", "Unity tests (EditMode)", Path("/work/MyGame"), Path("/work/e.log"))
        waits.waiting("a free Unity Editor slot", "a Unity Editor runs outside any lease: pid 4, a batch job of project task-ab12cd", 65)
        runs = unityruns.Recorder(self.home, "unity-run-2", "Unity tests (PlayMode)", Path("/work/OtherGame"))
        runs.unity_started()
        ended = unityruns.Recorder(self.home, "unity-run-3", "Unity build", Path("/work/MyGame"))
        ended.unity_started()
        ended.end("STALL", "no progress for 600 s; the test that ran: A.B.C (4 of 10 done)")
        manager = lease.LeaseManager(self.home)
        manager.acquire("unity-project:0123", "dev@mac", "unity-run-1", 300, "Unity tests (EditMode)", os.getpid(), worktree="/work/MyGame")
        manager.acquire("unity-project:4567", "dev@mac", "pipeline-1", 300, "a build", os.getpid(), worktree="/work/ThirdGame")
        code, out, _ = self.valtrion("job", "list")
        self.assertEqual(constants.EXIT_PASS, code)
        self.assertIn("1 running, 1 waiting", out)
        for expected in (f"WAITING  {waits.id}  project MyGame  Unity tests (EditMode)  for 1 min", "it waits for a free Unity Editor slot: a Unity Editor runs outside",
                         "log: /work/e.log" if os.name != "nt" else "log: ", f"RUNNING  {runs.id}  project OtherGame", f"STALL  {ended.id}  project MyGame", "the test that ran: A.B.C",
                         "valtrion job cancel <id>", "unity-project:4567 (ThirdGame)  a build"):
            self.assertIn(expected, out)
        self.assertNotIn("unity-project:0123", out, "the lease of a listed run is not listed again")
        _, text, _ = self.valtrion("job", "list", "--json")
        document = json.loads(text)
        self.assertEqual({"jobs", "leases", "unityRuns"}, set(document))
        self.assertEqual(["ended", "running", "waiting"], sorted(run["activity"] for run in document["unityRuns"]))

    def test_the_job_commands_take_the_id_of_a_unity_run(self):
        record = unityruns.Recorder(self.home, "unity-run-1", "Unity tests (EditMode)", Path("/work/MyGame"), Path("/work/e.log"))
        record.end(constants.CANCELLED, "stopped by `valtrion job cancel`")
        code, out, _ = self.valtrion("job", "status", record.id)
        self.assertEqual((constants.EXIT_PASS, "CANCELLED"), (code, json.loads(out)["status"]))
        code, out, _ = self.valtrion("job", "watch", record.id)
        self.assertEqual((constants.EXIT_BLOCKED, f"GDV-RESULT BLOCKED job={record.id} reason=CANCELLED: stopped by `valtrion job cancel`"), (code, out.splitlines()[-1]))
        self.assertIn("The run was CANCELLED (somebody stopped it).", out, "the same word as `job status`, `job list` and the run itself")
        code, out, _ = self.valtrion("job", "cancel", record.id)
        self.assertEqual((constants.EXIT_PASS, "already ended"), (code, json.loads(out)["note"]))
        code, _, err = self.valtrion("job", "tail", record.id)
        self.assertEqual(constants.EXIT_BLOCKED, code)
        self.assertIn("has no event log", err)
        for action in ("status", "watch", "cancel"):
            code, _, err = self.valtrion("job", action, "unity-20260101-000000-1")
            self.assertEqual(constants.EXIT_BLOCKED, code, action)
            self.assertIn("unknown run", err)

    def test_an_unfinished_job_is_listed_however_many_newer_ones_ended(self):
        self.add("job-running", pid=os.getpid(), events=[self.STEP])
        entry = self.home / "jobs" / "job-running.json"
        os.utime(entry, (entry.stat().st_mtime - 1000,) * 2)
        for number in range(4):
            self.add(f"job-{number}", state="finished", status="PASS")
        _, out, _ = self.valtrion("job", "list", "--limit", "2")
        self.assertIn("RUNNING  job-running", out)
        self.assertEqual(2, out.count("  PASS  "))

    def test_the_job_that_ended_last_is_shown_first_even_when_it_started_long_ago(self):
        self.add("job-long", state="finished", status="FAIL")
        entry = self.home / "jobs" / "job-long.json"
        os.utime(entry, (entry.stat().st_mtime - 9000,) * 2)
        for number in range(3):
            self.add(f"job-{number}", state="finished", status="PASS", created=core.format_utc(core.now() - timedelta(minutes=5)))
            self.add(f"job-running-{number}", pid=os.getpid())
        _, out, _ = self.valtrion("job", "list", "--limit", "1")
        self.assertIn("FAIL  job-long", out)
        self.assertNotIn("PASS  ", out)

    def test_the_command_line_stays_out_of_the_dashboard_snapshot(self):
        self.add("job-running", pid=os.getpid())
        self.assertNotIn("pytest", json.dumps(dashboard.job_list(self.home, core.now())))
        self.assertIn("pytest", self.valtrion("job", "list")[1])

    def test_nothing_running_is_said_plainly(self):
        code, out, _ = self.valtrion("job", "list")
        self.assertEqual(constants.EXIT_PASS, code)
        self.assertIn("0 running, 0 waiting", out)

    def test_status_says_when_the_runner_is_gone(self):
        self.add("job-lost", created=core.format_utc(core.now() - timedelta(hours=3)))
        code, out, err = self.valtrion("job", "status", "job-lost")
        self.assertEqual((constants.EXIT_PASS, "running"), (code, json.loads(out)["state"]))
        self.assertIn("is gone", err)

    def test_a_job_stops_waiting_when_it_gets_the_lease_or_its_phase_ends(self):
        def waiting(*events):
            shutil.rmtree(self.home, ignore_errors=True)
            self.add("job", pid=os.getpid(), events=events)
            return dashboard.job_list(self.home, core.now())[0]["waiting"]

        self.assertEqual("test-db", waiting(self.WAIT)["resource"])
        self.assertIsNone(waiting(self.WAIT, {"type": "lease.acquired", "message": "test-db"}))
        disk = {"type": "progress", "data": {"phase": "waiting-disk"}}
        self.assertEqual("disk", waiting(disk)["resource"])
        self.assertIsNone(waiting(disk, {"type": "progress", "data": {"phase": None}}))
        build = {"type": "progress", "data": {"phase": "waiting-build"}}
        self.assertIsNone(waiting(build, {"type": "lease.acquired", "message": "unity-editor:slot1"}))

    @unittest.skipUnless(shutil.which("node"), "needs node to run the script of the page")
    def test_the_page_does_not_count_a_waiting_job_as_running(self):
        script = dashboardpage.SCRIPT
        helpers = script[script.index("const isWaiting"):script.index("function waitingCard")]
        jobs_text = json.dumps([{"active": True, "waiting": {"resource": "test-db"}}, {"active": True, "waiting": None}, {"active": True},
                                {"active": False, "activity": "lost", "state": "running"}, {"active": False, "status": "FAIL"}])
        done = subprocess.run(["node", "-e", f"{helpers}; const j = {jobs_text}; console.log(JSON.stringify([j.map(jobState), j.filter(isRunning).length]))"],
                              capture_output=True, text=True, timeout=30)
        self.assertEqual([["waiting", "running", "running", "lost", "FAIL"], 2], json.loads(done.stdout), done.stderr)
        self.assertNotIn("filter((j) => j.active)", script, "every count tells waiting from running")


if __name__ == "__main__":
    unittest.main()
