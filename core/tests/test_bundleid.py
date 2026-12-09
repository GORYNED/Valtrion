"""The application id of a run stage, read from the Unity project (#184)."""

import tempfile
import unittest
from pathlib import Path

from valtrion import bundleid

ASSET = """PlayerSettings:
  productName: Game
  applicationIdentifier:
    Android: com.example.game
    Standalone: com.example.desktop
    iPhone: com.example.game.ios
  buildNumber:
    iPhone: 3
"""


class BundleIdTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(folder.cleanup)
        self.project = Path(folder.name)
        (self.project / "ProjectSettings").mkdir()

    def settings(self, text):
        (self.project / bundleid.SETTINGS).write_text(text, encoding="utf-8")

    def test_the_id_of_each_platform_is_read(self):
        self.settings(ASSET)
        self.assertEqual(("com.example.game", None), bundleid.read(self.project, "android"))
        self.assertEqual(("com.example.game.ios", None), bundleid.read(self.project, "ios"))
        self.assertEqual(("com.example.desktop", None), bundleid.read(self.project, "macos"))

    def test_the_value_of_another_block_is_not_taken(self):
        self.settings(ASSET.replace("    Android: com.example.game\n", ""))
        value, why = bundleid.read(self.project, "android")
        self.assertIsNone(value)
        self.assertIn("no application id for android", why)
        self.assertIn("applicationIdentifier.Android", why)

    def test_an_empty_block_or_an_empty_value_is_missing(self):
        for text in ("  applicationIdentifier: {}\n  buildNumber:\n    Android: 1\n", "  applicationIdentifier:\n    Android: \n  buildNumber:\n    Android: 1\n",
                     "  productName: Game\n"):
            with self.subTest(text):
                self.settings(text)
                value, why = bundleid.read(self.project, "android")
                self.assertIsNone(value)
                self.assertIn("no application id for android", why)

    def test_a_quoted_value_loses_its_quotes(self):
        self.settings("  applicationIdentifier:\n    Android: 'com.example.game'\n")
        self.assertEqual(("com.example.game", None), bundleid.read(self.project, "android"))

    def test_a_value_that_is_not_an_identifier_is_refused(self):
        self.settings("  applicationIdentifier:\n    Android: com.example.game; rm -rf\n")
        value, why = bundleid.read(self.project, "android")
        self.assertIsNone(value)
        self.assertIn("is not an identifier", why)

    def test_a_missing_settings_file_is_named(self):
        value, why = bundleid.read(self.project, "android")
        self.assertIsNone(value)
        self.assertIn("is not readable", why)

    def test_the_windows_player_and_the_editor_have_no_id_to_read(self):
        self.settings(ASSET)
        for platform in ("windows", "editor"):
            value, why = bundleid.read(self.project, platform)
            self.assertIsNone(value)
            self.assertIn("give args.app", why)

    def test_which_stages_take_the_id_from_the_project(self):
        for args in ({}, {"app": None}, {"app": ""}, {"app": "  "}, {"app": "@project.bundleId"}):
            self.assertTrue(bundleid.wants_project_id(args), args)
        for args in ({"app": "com.example.game"}, {"app": "editor"}, {"app": 5}):
            self.assertFalse(bundleid.wants_project_id(args), args)


if __name__ == "__main__":
    unittest.main()
