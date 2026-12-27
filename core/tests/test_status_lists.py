"""The ways a run can end are defined once, in `valtrion.constants`; every list of them in the repository must agree with it."""

import json
import re
import unittest
from pathlib import Path

from valtrion import constants, unityrerun

ROOT = Path(__file__).resolve().parents[2]
ENDINGS = (*constants.STATUSES, constants.CANCELLED)
UNITY_DOC = "integrations/unity/com.goryned.valtrion.unity/Documentation~/index.md"
NUMBERS = {"page.html": "Five Six Seven Eight Nine Ten", "page.ru.html": "Пять Шесть Семь Восемь Девять Десять"}


def _text(path: str) -> str:
    return (ROOT / path).read_text(encoding="utf-8")


class StatusListTests(unittest.TestCase):
    def test_the_status_tables_of_the_docs(self):
        tables = {
            "docs/contracts.md": constants.STATUSES,
            UNITY_DOC: constants.STATUSES,
            "docs/agent-guide.md": (*ENDINGS, unityrerun.STATUS_NOTHING_TO_RUN),
        }
        for path, expected in tables.items():
            with self.subTest(path=path):
                self.assertEqual(sorted(expected), sorted(re.findall(r"^\| `([A-Z_]{4,})` \|", _text(path), re.MULTILINE)))

    def test_the_exit_codes_in_the_docs(self):
        for path in ("docs/contracts.md", UNITY_DOC):
            for status, code in re.findall(r"^\| `([A-Z_]{4,})` \|.*\| (\d) \|$", _text(path), re.MULTILINE):
                with self.subTest(path=path, status=status):
                    self.assertEqual(constants.exit_code_for_status(status), int(code))
        rows = dict(re.findall(r"^\| (\d) \| (.*) \|$", _text("docs/cli.md"), re.MULTILINE))
        for status in ENDINGS:
            with self.subTest(status=status):
                self.assertIn(f"`{status}`", rows[str(constants.exit_code_for_status(status))])

    def test_the_page_for_goryned_com(self):
        """After a change here run `python publishing/build_page.py`."""
        listed = [item["value"] for item in json.loads(_text("publishing/page.texts.json"))["endings"]["items"]]
        self.assertEqual(sorted(ENDINGS), sorted(listed))
        for page, words in NUMBERS.items():
            with self.subTest(page=page):
                html = _text(f"publishing/{page}")
                shown = [name.replace("<wbr>", "") for name in re.findall(r'<li class="valtrion-way [^"]*">\s*<h3>(.*?)</h3>', html)]
                self.assertEqual(listed, shown)
                self.assertIn(f"<h2>{words.split()[len(ENDINGS) - 5]} ", html)


if __name__ == "__main__":
    unittest.main()
