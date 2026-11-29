"""The app removes Windows' "downloaded from the internet" mark from its own DLLs before the window
library loads (a marked DLL makes pythonnet fail with "Failed to resolve Python.Runtime.Loader.Initialize").

    venv\Scripts\python -m unittest tests/test_unblock.py
"""

import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

from tests.test_plan_runner import SERVER  # noqa: F401 - sets UTAR_BASE_URL (mock) before src loads

from src.utils import unblock
from src.utils.unblock import MARK, unblock_bundle, unblock_folder

WINDOWS = sys.platform == "win32"


def mark(path):
    with open(path + MARK, "w") as stream:
        stream.write("[ZoneTransfer]\r\nZoneId=3\r\n")


@unittest.skipUnless(WINDOWS, "the mark is a Windows (NTFS) feature")
class UnblockTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.mkdtemp(prefix="utar_unblock_")
        self.addCleanup(shutil.rmtree, self.folder, True)
        os.makedirs(os.path.join(self.folder, "sub"))
        self.dll = os.path.join(self.folder, "sub", "Python.Runtime.dll")
        self.other = os.path.join(self.folder, "notes.txt")
        for path in (self.dll, self.other):
            open(path, "w").close()
            mark(path)

    def test_dll_marks_are_removed_and_other_files_left_alone(self):
        self.assertEqual(unblock_folder(self.folder), 1)
        self.assertFalse(os.path.exists(self.dll + MARK))
        self.assertTrue(os.path.exists(self.other + MARK))
        self.assertTrue(os.path.exists(self.dll))  # the file itself is untouched

    def test_files_without_a_mark_are_fine(self):
        unblock_folder(self.folder)
        self.assertEqual(unblock_folder(self.folder), 0)

    def test_bundle_unblock_only_runs_in_the_packaged_app(self):
        self.assertEqual(unblock_bundle(), 0)  # a normal run (not frozen) does nothing
        self.assertTrue(os.path.exists(self.dll + MARK))

    def test_packaged_app_unblocks_its_own_folder(self):
        with mock.patch.object(sys, "frozen", True, create=True), \
                mock.patch.object(sys, "_MEIPASS", self.folder, create=True):
            self.assertEqual(unblock.unblock_bundle(), 1)
        self.assertFalse(os.path.exists(self.dll + MARK))


if __name__ == "__main__":
    unittest.main()
