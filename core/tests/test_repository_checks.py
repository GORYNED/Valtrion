"""The checks for contributors: `tools/check.py` and the Claude Code hook that runs the privacy check before a push."""
from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPOSITORY = Path(__file__).resolve().parents[2]
HOOK = REPOSITORY / ".claude" / "hooks" / "check_before_push.py"


def load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


check = load("repository_check", REPOSITORY / "tools" / "check.py")
hook = load("check_before_push", HOOK)


class CheckTests(unittest.TestCase):
    def run_code(self, code: str, needs_tests: bool = False):
        return check.run("x", [sys.executable, "-c", code], REPOSITORY, needs_tests)

    def test_the_exit_code_decides(self):
        self.assertTrue(self.run_code("print('ok')").passed)
        failed = self.run_code("print('why'); raise SystemExit(1)")
        self.assertFalse(failed.passed)
        self.assertIn("why", failed.output)

    def test_a_test_file_in_which_no_test_ran_does_not_pass(self):
        self.assertFalse(self.run_code("print('Ran 0 tests in 0.0s')", True).passed)
        self.assertFalse(self.run_code("pass", True).passed)
        self.assertEqual((True, 3, 2), self.run_code("print('Ran 3 tests in 0.0s\\n\\nOK (skipped=2)')", True)[1:4])

    def test_a_check_that_hangs_is_stopped_and_fails(self):
        with mock.patch.object(check, "TIMEOUT_SEC", 1):
            self.assertFalse(self.run_code("import time; time.sleep(30)").passed)

    def test_one_failure_fails_the_whole_and_is_named_last(self):
        def fake(name, *_):
            return check.Outcome(name, name != "check_release.py", 5, 2, 0.0, "the reason \u2713 \ufffd")

        output = io.TextIOWrapper(io.BytesIO(), encoding="cp1252", newline="\n")  # a piped Windows console
        with mock.patch.object(check, "run", fake), contextlib.redirect_stdout(output):
            self.assertEqual(1, check.main(["--fast"]))
        output.flush()
        text = output.buffer.getvalue().decode("cp1252")
        self.assertIn("--- check_release.py\nthe reason", text)
        self.assertIn("--- check_privacy.py\n", text, "its list of images is shown when it passes too")
        self.assertNotIn("--- check_contracts.py", text)
        self.assertIn("15 tests (6 skipped)", text)
        self.assertEqual("FAILED: check_release.py", text.splitlines()[-1])


class WorkflowTests(unittest.TestCase):
    def jobs(self, path: Path) -> dict[str, str]:
        """The text of every job by its id. Core has no YAML reader, so this relies on the two-space indent of these files."""
        _, _, text = path.read_text(encoding="utf-8").partition("\njobs:\n")
        parts = re.split(r"^  ([\w-]+):\n", text, flags=re.MULTILINE)
        return dict(zip(parts[1::2], parts[2::2]))

    def test_actions_are_pinned_and_every_job_has_a_time_limit(self):
        paths = sorted((REPOSITORY / ".github" / "workflows").glob("*.yml"))
        self.assertTrue(paths)
        for path in paths:
            for used in re.findall(r"^[ -]*uses: *(.+)$", path.read_text(encoding="utf-8"), re.MULTILINE):
                if not used.startswith("./"):
                    self.assertRegex(used, r"^[\w./-]+@[0-9a-f]{40} # v\d+(\.\d+)*$", path.name)
            jobs = self.jobs(path)
            self.assertTrue(jobs, path.name)
            for name, body in jobs.items():
                self.assertRegex(body, r"(?m)^    timeout-minutes: \d+$", f"{path.name}: {name}")

    def test_the_required_check_waits_for_every_other_job(self):
        jobs = self.jobs(REPOSITORY / ".github" / "workflows" / "ci.yml")
        last = jobs.pop("passed")
        self.assertIn("    name: ci passed\n    if: ${{ always() }}\n", last)
        self.assertEqual(sorted(jobs), sorted(re.search(r"needs: \[(.+)\]", last).group(1).split(", ")))


class PushTests(unittest.TestCase):
    def test_a_push_is_found_in_the_shapes_an_agent_writes(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
            here = Path(folder)
            other = here / "other"
            other.mkdir()
            for command in ("git push", "git push -u origin", "git add . && git push", "A=1 git push", "git -c a.b=c push", "{ git push; }",
                            'git commit -m "a; b" ; git push', "git status\ngit push", "if true; then git push; fi", "timeout 60 git push",
                            "env A=1 git push", "git push origin :gone"):
                self.assertEqual([(here, ["HEAD"])], hook.pushes(command, here), command)
            for command in ("git -C other push", "cd other && git push", f'git -C "{other.as_posix()}" push'):
                self.assertEqual([(other, ["HEAD"])], hook.pushes(command, here), command)
            self.assertEqual([(here, ["a", "b"])], hook.pushes("git push -u origin a +b:c", here))

    def test_a_windows_path_without_quotes_is_read_as_the_shell_reads_it(self):
        here = Path("start")
        for command in (r"git -C D:\work\x push", r"cd D:\work\x; git push", r"Set-Location D:\work\x; git push",
                        r"set-location -LiteralPath 'D:\work\x'; git push", r"sl D:\work\x; git push"):
            self.assertEqual([(here / r"D:\work\x", ["HEAD"])], hook.pushes(command, here, powershell=True), command)
        self.assertEqual([(here / "D:workx", ["HEAD"])], hook.pushes(r"git -C D:\work\x push", here), "Bash removes the backslashes")

    def test_a_push_of_many_refs_checks_all_of_them(self):
        here = Path("start")
        for command, refs in (("git push --all", ["--branches"]), ("git push origin --branches", ["--branches"]), ("git push --mirror", ["--all"]),
                              ("git push --tags", ["HEAD", "--tags"]), ("git push origin a --tags", ["a", "--tags"]),
                              ("git push origin 'refs/heads/*'", ["--branches"])):
            self.assertEqual([(here, refs)], hook.pushes(command, here), command)

    def test_other_commands_are_not_a_push(self):
        for command in ("git status", "git stash push", 'git commit -m "git push"', "echo git push", "git log --grep push", ""):
            self.assertEqual([], hook.pushes(command, REPOSITORY), command)


class PushedCommitsTests(unittest.TestCase):
    PRIVATE = "see /home/ivanov/work\n"  # privacy: ok

    def setUp(self):
        folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(folder.cleanup)
        self.repo = Path(folder.name) / "\u043f\u0440\u043e\u0435\u043a\u0442"
        remote = Path(folder.name) / "remote.git"
        subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True, capture_output=True)
        subprocess.run(["git", "init", "-q", "-b", "main", str(self.repo)], check=True, capture_output=True)
        self.git("config", "user.email", "a@example.com")
        self.git("config", "user.name", "a")
        self.git("remote", "add", "origin", str(remote))
        self.commit("tools/check_privacy.py", "# only marks a checkout of this repository\n")
        self.commit("old.txt", self.PRIVATE)
        self.git("push", "-q", "origin", "main")

    def git(self, *arguments):
        subprocess.run(["git", *arguments], cwd=self.repo, check=True, capture_output=True)

    def commit(self, name, text):
        path = self.repo / name
        path.parent.mkdir(exist_ok=True)
        path.write_text(text, encoding="utf-8")
        self.git("add", ".")
        self.git("commit", "-q", "-m", "change")

    def push(self, command="git push"):
        event = json.dumps({"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(self.repo)}, ensure_ascii=False)
        done = subprocess.run([sys.executable, str(HOOK)], input=event.encode("utf-8"), capture_output=True, timeout=60)
        return done.returncode, done.stderr.decode("utf-8", "replace")

    def test_what_a_remote_already_has_does_not_stop_a_clean_push(self):
        self.commit("a.txt", "fine\n")
        self.assertEqual((0, ""), self.push())

    def test_a_private_path_stops_the_push_even_when_a_later_commit_removes_it(self):
        self.commit("a.txt", self.PRIVATE)
        self.commit("a.txt", "fine\n")
        code, reason = self.push()
        self.assertEqual(2, code)
        self.assertRegex(reason, r"[0-9a-f]{7,} a\.txt:1: user-folder")

    def test_the_branch_that_is_named_is_checked(self):
        self.git("checkout", "-q", "-b", "other")
        self.commit("a.txt", self.PRIVATE)
        self.git("checkout", "-q", "main")
        self.assertEqual(0, self.push()[0])
        self.assertEqual(2, self.push("git push origin other")[0])

    def test_every_branch_and_tag_that_is_pushed_is_checked(self):
        self.git("checkout", "-q", "-b", "other")
        self.commit("a.txt", self.PRIVATE)
        self.git("checkout", "-q", "main")
        self.assertEqual(0, self.push()[0])
        self.assertEqual(2, self.push("git push --all")[0])
        self.assertEqual(0, self.push("git push --tags")[0])
        self.git("tag", "x", "other")
        self.assertEqual(2, self.push("git push --tags")[0])

    def test_a_folder_that_cannot_be_found_stops_the_push(self):
        for command in ("git -C missing push", 'cd "$FOLDER" && git push'):
            code, reason = self.push(command)
            self.assertEqual(2, code, command)
            self.assertIn("folder", reason)

    def test_another_repository_is_left_alone(self):
        (self.repo / "tools" / "check_privacy.py").unlink()
        self.commit("a.txt", self.PRIVATE)
        self.assertEqual((0, ""), self.push())


if __name__ == "__main__":
    unittest.main()
