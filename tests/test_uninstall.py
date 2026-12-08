"""Removing the downloaded browser and the app folder. Uses a temp browsers folder, never the real one.

    venv\\Scripts\\python -m unittest tests/test_uninstall.py
"""

import os
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from tests.test_plan_runner import SERVER  # noqa: F401 - sets UTAR_BASE_URL (mock) before src loads

from src.utils import browser_setup, uninstall


class RemoveBrowserTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="utar_browsers_"))
        self.addCleanup(shutil.rmtree, self.root, True)
        patcher = mock.patch.dict(os.environ, {browser_setup.ENV: str(self.root)})
        patcher.start()
        self.addCleanup(patcher.stop)
        revision = browser_setup.expected_chromium_revision()
        self.assertTrue(revision)
        self.ours = [self.root / f"chromium-{revision}", self.root / f"chromium_headless_shell-{revision}"]
        for folder in self.ours:
            folder.mkdir()
            (folder / "big.bin").write_bytes(b"x" * 2048)
        (self.ours[0] / "INSTALLATION_COMPLETE").write_text("")
        self.other = self.root / "firefox-1"  # another program's browser in the same folder
        self.other.mkdir()

    def test_only_this_apps_browser_folders_are_found(self):
        self.assertEqual(sorted(p.name for p in uninstall.browser_folders()), sorted(p.name for p in self.ours))

    def test_remove_deletes_ours_and_keeps_the_others(self):
        self.assertTrue(browser_setup.chromium_status()["installed"])
        result = uninstall.remove_browser()
        self.assertEqual(result["errors"], [])
        self.assertEqual(sorted(result["removed"]), sorted(p.name for p in self.ours))
        self.assertFalse(browser_setup.chromium_status()["installed"])
        self.assertTrue(self.other.exists())
        self.assertTrue(self.root.exists())

    def test_the_browsers_folder_is_removed_when_it_ends_up_empty(self):
        self.other.rmdir()
        uninstall.remove_browser()
        self.assertFalse(self.root.exists())

    def test_nothing_installed_is_not_an_error(self):
        uninstall.remove_browser()
        self.assertEqual(uninstall.remove_browser(), {"removed": [], "freed_mb": 0, "errors": []})


class AppFolderTests(unittest.TestCase):
    def test_the_source_checkout_is_never_removed(self):
        self.assertIn("packaged app", uninstall.app_folder_removable() or "")
        with self.assertRaises(RuntimeError):
            uninstall.schedule_app_folder_removal()

    def test_a_folder_without_the_exe_is_refused(self):
        folder = tempfile.mkdtemp(prefix="utar_app_")
        self.addCleanup(shutil.rmtree, folder, True)
        with mock.patch.object(sys, "frozen", True, create=True):
            self.assertIn(uninstall.EXE_NAME, uninstall.app_folder_removable(folder))

    @unittest.skipUnless(sys.platform == "win32", "Windows helper script")
    def test_the_helper_deletes_the_folder_and_itself(self):
        folder = Path(tempfile.mkdtemp(prefix="utar_app_"))
        (folder / uninstall.EXE_NAME).write_text("x")
        (folder / "data").mkdir()
        (folder / "data" / "app.db").write_text("x")
        before = os.getcwd()
        os.chdir(folder)  # like the real exe, which runs with the app folder as its working directory
        self.addCleanup(os.chdir, before)
        with mock.patch.object(sys, "frozen", True, create=True):
            uninstall.schedule_app_folder_removal(str(folder))
        os.chdir(before)  # this process must not hold the folder either, as the real one has exited
        script = Path(tempfile.gettempdir()) / "unitreg_uninstall.cmd"
        deadline = time.time() + 20
        while time.time() < deadline and (folder.exists() or script.exists()):
            time.sleep(0.3)
        shutil.rmtree(folder, ignore_errors=True)
        self.assertFalse(folder.exists())
        self.assertFalse(script.exists())


if __name__ == "__main__":
    unittest.main()
