"""Tests that do not apply to the platform (`platformskip`): the NUnit category `Valtrion.PlatformSpecific` turns an inconclusive
test into a skip, and nothing else does."""

import unittest
from pathlib import Path

from valtrion import constants, platformskip

from .test_unity_run import UnityRunTestCase

CATEGORY = platformskip.CATEGORY


def prop(value):
    return f'<properties><property name="Category" value="{value}" /></properties>'


def case(name, result, categories=(), message=""):
    props = "".join(prop(c) for c in categories)
    reason = f'<reason><message><![CDATA[{message}]]></message></reason>' if message else ""
    failure = '<failure><message><![CDATA[boom]]></message></failure>' if result == "Failed" else ""
    return f'<test-case name="{name}" fullname="Game.{name}" result="{result}">{props}{reason}{failure}</test-case>'


def document(cases, suite_categories=(), passed=1, failed=0, inconclusive=1):
    props = "".join(prop(c) for c in suite_categories)
    return (f'<?xml version="1.0" encoding="utf-8"?>\n<test-run id="2" result="Failed" total="{passed + failed + inconclusive}" '
            f'passed="{passed}" failed="{failed}" inconclusive="{inconclusive}" skipped="0">'
            f'<test-suite type="TestFixture" name="Fixture" result="Failed">{props}{"".join(cases)}</test-suite></test-run>')


class JudgeTests(unittest.TestCase):
    def test_an_inconclusive_test_with_the_category_is_a_skip(self):
        verdict = platformskip.judge(document([case("Only", "Passed"), case("WindowsOnly", "Inconclusive", [CATEGORY])]))
        self.assertEqual((True, 1), (verdict.ok, verdict.skipped), verdict.reason)

    def test_the_category_of_the_fixture_counts_for_its_tests(self):
        verdict = platformskip.judge(document([case("Only", "Passed"), case("WindowsOnly", "Inconclusive")], suite_categories=[CATEGORY]))
        self.assertTrue(verdict.ok, verdict.reason)

    def test_an_inconclusive_test_without_the_category_stays_a_failure(self):
        verdict = platformskip.judge(document([case("Only", "Passed"), case("Odd", "Inconclusive", ["Slow"])]))
        self.assertFalse(verdict.ok)
        self.assertIn("without the category", verdict.reason)

    def test_one_unmarked_inconclusive_test_among_marked_ones_stays_a_failure(self):
        verdict = platformskip.judge(document([case("A", "Inconclusive", [CATEGORY]), case("B", "Inconclusive")], passed=0, inconclusive=2))
        self.assertFalse(verdict.ok)

    def test_a_failed_test_stays_a_failure_even_with_the_category(self):
        verdict = platformskip.judge(document([case("Bad", "Failed", [CATEGORY]), case("WindowsOnly", "Inconclusive", [CATEGORY])],
                                              passed=0, failed=1))
        self.assertFalse(verdict.ok)

    def test_a_failed_case_is_a_failure_when_the_counts_say_nothing_failed(self):
        verdict = platformskip.judge(document([case("Bad", "Failed"), case("WindowsOnly", "Inconclusive", [CATEGORY])], failed=0))
        self.assertFalse(verdict.ok)

    def test_the_message_of_the_test_is_not_read(self):
        text = "Assume.That(Application.platform == RuntimeOperatingSystem) is not satisfied"
        verdict = platformskip.judge(document([case("Windows", "Inconclusive", message=text)]))
        self.assertFalse(verdict.ok)

    def test_the_run_must_count_what_the_cases_show(self):
        verdict = platformskip.judge(document([case("WindowsOnly", "Inconclusive", [CATEGORY])], inconclusive=2))
        self.assertFalse(verdict.ok)
        self.assertIn("counts inconclusive", verdict.reason)

    def test_no_inconclusive_test_is_not_a_skip(self):
        self.assertFalse(platformskip.judge(document([case("Only", "Passed")], inconclusive=0)).ok)

    def test_unreadable_or_foreign_files_stay_a_failure(self):
        for text in ("", "<test-run", "<other/>", '<!DOCTYPE x [<!ENTITY a "b">]><test-run failed="0" inconclusive="1"/>'):
            with self.subTest(text):
                self.assertFalse(platformskip.judge(text).ok)


class RunTests(UnityRunTestCase):
    def results(self, text):
        path = self.base / "fixture-results.xml"
        path.write_text(text, encoding="utf-8")
        return str(path)

    def run_unity(self, text):
        output = self.base / "out" / "results.xml"
        return self.unity("-runTests", "-testPlatform", "EditMode", "-testResults", str(output), "--exit", "2",
                          "--results-copy", self.results(text))

    def test_a_run_with_only_platform_skips_is_a_pass(self):
        code, lines, _ = self.run_unity(document([case("Only", "Passed"), case("WindowsOnly", "Inconclusive", [CATEGORY])]))
        self.assertEqual((constants.EXIT_PASS, "STATUS PASS"), (code, lines[-1]), lines)
        self.assertIn(CATEGORY, lines[-2])

    def test_a_run_with_a_failure_stays_a_fail(self):
        code, lines, _ = self.run_unity(document([case("Bad", "Failed"), case("WindowsOnly", "Inconclusive", [CATEGORY])], passed=0, failed=1))
        self.assertEqual((constants.EXIT_FAIL, "STATUS FAIL"), (code, lines[-1]))

    def test_a_run_with_another_inconclusive_test_stays_a_fail(self):
        code, lines, _ = self.run_unity(document([case("Odd", "Inconclusive")]))
        self.assertEqual((constants.EXIT_FAIL, "STATUS FAIL"), (code, lines[-1]))

    def test_a_result_file_that_this_run_did_not_write_is_not_read(self):
        output = self.base / "out" / "results.xml"
        output.parent.mkdir()
        output.write_text(document([case("WindowsOnly", "Inconclusive", [CATEGORY])]), encoding="utf-8")
        code, lines, _ = self.unity("-runTests", "-testResults", str(output), "--exit", "2")
        self.assertEqual((constants.EXIT_FAIL, "STATUS FAIL"), (code, lines[-1]))

    def test_another_exit_code_is_not_changed(self):
        output = self.base / "out" / "results.xml"
        code, lines, _ = self.unity("-runTests", "-testResults", str(output), "--exit", "3", "--results-copy",
                                    self.results(document([case("WindowsOnly", "Inconclusive", [CATEGORY])])))
        self.assertEqual((constants.EXIT_FAIL, "STATUS FAIL"), (code, lines[-1]))


if __name__ == "__main__":
    unittest.main()
