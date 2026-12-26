"""Which files of a stopped test run are removed from `Assets`, and which never."""
from __future__ import annotations

import os
import shutil
import tempfile
import unittest
from pathlib import Path

from valtrion import testscenes

TICKS = "InitTestScene638712345678901234.unity"  # Unity Test Framework 1.1
GUID = "InitTestScene0a1b2c3d-1111-2222-3333-444455556666.unity"  # 1.4


class TestSceneTests(unittest.TestCase):
    def setUp(self) -> None:
        self.project = Path(tempfile.mkdtemp(prefix="valtrion-scenes-"))
        self.addCleanup(shutil.rmtree, self.project, True)
        self.assets = self.project / "Assets"
        self.assets.mkdir()

    def add(self, *names):
        for name in names:
            (self.assets / name).write_text("x", encoding="utf-8")

    def left(self):
        return sorted(path.name for path in self.assets.iterdir())

    def test_new_scenes_and_their_meta_files_go(self):
        before = testscenes.present(self.project)
        self.add(TICKS, TICKS + ".meta", GUID, GUID + ".meta")
        self.assertEqual(sorted([TICKS, TICKS + ".meta", GUID, GUID + ".meta"]), testscenes.remove_new(self.project, before))
        self.assertEqual([], self.left())

    def test_what_was_there_before_stays(self):
        self.add(GUID)
        self.assertEqual([], testscenes.remove_new(self.project, testscenes.present(self.project)))
        self.assertEqual([GUID], self.left())

    def test_names_the_framework_does_not_give_stay(self):
        names = ["InitTestScene.unity", "InitTestScene1.unity", "InitTestSceneMine.unity", "MyInitTestScene638712345678901234.unity",
                 TICKS + ".bak", GUID.replace(".unity", ".prefab")]
        before = testscenes.present(self.project)
        self.add(*names)
        self.assertEqual([], testscenes.remove_new(self.project, before))
        self.assertEqual(sorted(names), self.left())

    def test_folders_and_links_stay(self):
        before = testscenes.present(self.project)
        (self.assets / TICKS).mkdir()
        try:
            os.symlink(self.project / "elsewhere.unity", self.assets / GUID)
        except (OSError, NotImplementedError):  # Windows without the right to make links
            pass
        names = self.left()
        self.assertEqual([], testscenes.remove_new(self.project, before))
        self.assertEqual(names, self.left())

    def test_a_folder_that_could_not_be_read_before_means_nothing_is_removed(self):
        self.add(GUID)
        self.assertIsNone(testscenes.present(self.project / "missing"))
        self.assertEqual([], testscenes.remove_new(self.project, None))
        self.assertEqual([GUID], self.left())


if __name__ == "__main__":
    unittest.main()
