"""The app version shown in the window and logged at start.

    venv\\Scripts\\python -m unittest tests/test_version.py
"""

import re
import unittest

from tests.test_plan_runner import SERVER  # noqa: F401 - sets UTAR_BASE_URL (mock) before src loads

from src.utils import version
from src.web_backend import DesktopApi


class VersionTests(unittest.TestCase):
    def test_the_source_default_is_dev_and_the_workflow_replaces_it(self):
        # A committed "dev" means a build that did not come from the release workflow is easy to spot.
        self.assertRegex(version.APP_VERSION, r"^(dev|v\d+\.\d+\.\d+(-\w+)?|build-\d+)$")

    def test_the_api_returns_the_version(self):
        self.assertEqual(DesktopApi.get_version(None), version.APP_VERSION)

    def test_the_workflow_writes_the_same_file_the_app_reads(self):
        with open(".github/workflows/build-and-release.yml", encoding="utf-8") as handle:
            text = handle.read()
        self.assertIn(r"src\utils\version.py", text)
        self.assertTrue(re.search(r"APP_VERSION = ", text))


if __name__ == "__main__":
    unittest.main()
