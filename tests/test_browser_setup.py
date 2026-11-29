"""Reading `playwright install` output for the download bar.

    venv\\Scripts\\python -m unittest tests/test_browser_setup.py
"""

import unittest

from tests.test_plan_runner import SERVER  # noqa: F401 - sets UTAR_BASE_URL (mock) before src loads

from src.utils.browser_setup import parse_install_line

ESC = chr(27)


class ParseInstallLineTests(unittest.TestCase):
    def test_percent_and_size_from_a_progress_line(self):
        line = "|" + "■" * 16 + " " * 64 + "|  45% of 170.4 MiB"
        self.assertEqual(parse_install_line(line), {"percent": 45, "size": "170 MB"})

    def test_the_file_being_downloaded_is_named_without_version_or_colour_codes(self):
        line = (f"Downloading Chromium 141.0.7390.37 (playwright build v1194){ESC}[2m "
                f"from https://cdn.playwright.dev/x.zip{ESC}[22m")
        self.assertEqual(parse_install_line(line), {"item": "Chromium", "percent": 0, "size": ""})

    def test_other_files_get_plain_names(self):
        self.assertEqual(parse_install_line("Downloading Chromium Headless Shell 141.0 (playwright build v1) from x")["item"],
                         "Chromium (hidden mode)")
        self.assertEqual(parse_install_line("Downloading FFmpeg (playwright ffmpeg v1013) from x")["item"], "Video tools")
        self.assertEqual(parse_install_line("Downloading Winldd (playwright winldd v1007) from x")["item"], "Helper files")

    def test_percent_never_goes_over_100(self):
        self.assertEqual(parse_install_line("|■■|  120% of 1.6 MiB")["percent"], 100)

    def test_other_lines_are_ignored(self):
        self.assertEqual(parse_install_line("Chromium 141 downloaded to C:\\x"), {})
        self.assertEqual(parse_install_line(""), {})


if __name__ == "__main__":
    unittest.main()
