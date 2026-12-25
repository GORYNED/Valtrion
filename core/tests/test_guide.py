import argparse
import contextlib
import io
import re
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from valtrion import cli, constants, guide, wheel

ROOT = Path(__file__).resolve().parents[2]
#: Texts an agent takes its commands from; a command or option that does not exist would send it (and the person) into an error.
AGENT_TEXTS = ("docs/agent-guide.md", "docs/ai-agent-setup.md", "docs/ai-agent-setup-detailed.md", "README.md", "docs/quick-start.md",
               "docs/unity-quick-start.md")


def _subparsers(parser: argparse.ArgumentParser) -> dict:
    return next((action.choices for action in parser._actions if isinstance(action, argparse._SubParsersAction)), {})


def _commands(text: str) -> list[str]:
    """Every `valtrion ...` command in the text: in backticks, or a line of a code block with its continuation lines."""
    found = [" ".join(item.split()) for item in re.findall(r"`(valtrion [a-z<-][^`]*)`", text)]
    joined = re.sub(r"[ \t]*[\\`]\n[ \t]*", " ", text)
    return found + [line.strip() for line in joined.splitlines() if re.match(r"\s*valtrion [a-z-]", line) and "`" not in line]


def _problem(command: str) -> str | None:
    words = command.split(" -- ")[0].split()[1:]
    parser = cli.build_parser()
    while words and not words[0].startswith("-") and _subparsers(parser):
        if words[0].startswith("<"):
            return None  # a placeholder such as `valtrion <command> --help`
        if words[0] not in _subparsers(parser):
            return f"unknown command {words[0]!r}"
        parser = _subparsers(parser)[words.pop(0)]
    options = {option for action in parser._actions for option in action.option_strings}
    return next((f"unknown option {word!r}" for word in words if re.fullmatch(r"--[a-z][a-z-]*", word) and word not in options), None)


class GuideTests(unittest.TestCase):
    def run_cli(self, *arguments: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(list(arguments))
        return code, out.getvalue(), err.getvalue()

    def test_guide_prints_the_document(self):
        code, out, _ = self.run_cli("guide")
        self.assertEqual(constants.EXIT_PASS, code)
        self.assertEqual((ROOT / "docs" / "agent-guide.md").read_text(encoding="utf-8").rstrip(), out.rstrip())

    def test_a_missing_guide_is_blocked(self):
        with mock.patch.object(cli, "guide_file", return_value=None):
            code, out, err = self.run_cli("guide")
        self.assertEqual((constants.EXIT_BLOCKED, ""), (code, out))
        self.assertIn("reinstall valtrion", err)

    def test_help_points_an_agent_to_the_guide(self):
        self.assertIn("`valtrion guide`", cli.build_parser().format_help().replace("\n", " "))

    def test_guide_is_ascii(self):
        """A Windows console shows other characters as escapes."""
        self.assertTrue(guide.guide_file().read_bytes().isascii())

    def test_every_status_is_explained(self):
        text = guide.guide_file().read_text(encoding="utf-8")
        for status in ("PASS", "FAIL", "BLOCKED", "NEEDS_PERMISSION", "STALL", "TIMEOUT", "NOTHING_TO_RUN"):
            self.assertIn(f"| `{status}` |", text)

    def test_installed_copy_prints_and_repacks_the_guide(self):
        """`hosts sync` builds the wheel for another computer from the installed copy, so the guide has to survive that too."""
        expected = (ROOT / "docs" / "agent-guide.md").read_bytes()
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            with zipfile.ZipFile(wheel.build_wheel(root / "first")) as archive:
                archive.extractall(root / "site")
            script = ("import sys; from pathlib import Path; sys.path.insert(0, sys.argv[1]); from valtrion import cli, wheel; "
                      "wheel.build_wheel(Path(sys.argv[2])); sys.exit(cli.main(['guide']))")
            done = subprocess.run([sys.executable, "-I", "-c", script, str(root / "site"), str(root / "second")], capture_output=True,
                                  text=True, encoding="utf-8", timeout=120)
            self.assertEqual(0, done.returncode, done.stderr)
            self.assertIn("# Agent guide", done.stdout)
            with zipfile.ZipFile(next((root / "second").iterdir())) as archive:
                self.assertEqual(expected, archive.read("valtrion/_agent_guide.md"))


class DocumentedCommandTests(unittest.TestCase):
    def test_commands_an_agent_reads_exist(self):
        for name in AGENT_TEXTS:
            commands = _commands((ROOT / name).read_text(encoding="utf-8"))
            self.assertTrue(commands, name)
            for command in commands:
                with self.subTest(document=name, command=command):
                    self.assertIsNone(_problem(command))

    def test_a_wrong_command_is_found(self):
        self.assertIsNone(_problem("valtrion job watch <job id>"))
        self.assertIn("command", _problem("valtrion job stop <job id>"))
        self.assertIn("option", _problem("valtrion gc --older 3"))


if __name__ == "__main__":
    unittest.main()
