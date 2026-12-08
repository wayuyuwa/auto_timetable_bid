"""Take the app's files off this PC: the downloaded browser, and the whole app.

The app is a zip with no installer, so it writes to only these places:
  * the app folder (data/ with plans and the saved login, logs/, config.ini, the exe)
  * the Chromium folders that "Install browser" downloaded (%LOCALAPPDATA%\\ms-playwright)
The browser window's own profile is private mode and the app's temp files are deleted when it
closes, so nothing else is left. remove_browser() deletes only the browser revisions this app
installs, never other programs' files in the same folder.
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from . import browser_setup
from .logger import setup_logger

logger = setup_logger(__name__)

EXE_NAME = "UnitRegTimetable.exe"
# What `playwright install chromium` downloads (names as in playwright's browsers.json).
INSTALLED_BY_APP = ("chromium", "chromium-headless-shell", "ffmpeg", "winldd")


def browser_folders() -> list[Path]:
    """The folders of this app's browser downloads that exist now."""
    try:
        data = json.loads((browser_setup._driver_dir() / "package" / "browsers.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        logger.warning("Cannot read Playwright browsers.json: %s", error)
        return []
    root = browser_setup.browsers_path()
    found = []
    for item in data.get("browsers", []):
        if item.get("name") in INSTALLED_BY_APP and item.get("revision"):
            folder = root / f"{item['name'].replace('-', '_')}-{item['revision']}"
            if folder.is_dir():
                found.append(folder)
    return found


def _size(folder: Path) -> int:
    total = 0
    for base, _dirs, files in os.walk(folder):
        for name in files:
            try:
                total += os.path.getsize(os.path.join(base, name))
            except OSError:
                pass
    return total


def remove_browser() -> dict:
    """Delete the downloaded browser. {"removed": [names], "freed_mb": n, "errors": [text]}."""
    try:
        from ..scrapers.playwright_scraper import close_kept_browser

        close_kept_browser()  # a browser left open would lock its files
    except Exception as error:  # noqa: BLE001
        logger.warning("Could not close the kept browser: %s", error)
    removed, errors, freed = [], [], 0
    for folder in browser_folders():
        size = _size(folder)
        try:
            shutil.rmtree(folder)
            removed.append(folder.name)
            freed += size
        except OSError as error:
            errors.append(f"{folder.name}: {error}")
    root = browser_setup.browsers_path()
    try:
        root.rmdir()  # only when nothing else is in it
    except OSError:
        pass
    logger.info("Removed the browser: %s (%d MB), errors: %s", removed, freed // (1024 * 1024), errors)
    return {"removed": removed, "freed_mb": round(freed / (1024 * 1024)), "errors": errors}


def app_folder_removable(folder: str | None = None) -> str | None:
    """Why the app folder cannot be removed, or None when it can. Only the packaged app: the
    source checkout must never be deleted."""
    if not getattr(sys, "frozen", False):
        return "Uninstall works only in the packaged app (UnitRegTimetable.exe)."
    folder = folder or os.path.dirname(sys.executable)
    if not os.path.isfile(os.path.join(folder, EXE_NAME)):
        return f"{EXE_NAME} was not found in {folder}."
    return None


def schedule_app_folder_removal(folder: str | None = None) -> str:
    """Start a hidden helper that deletes the app folder once this process has exited (Windows will
    not delete a running exe). Returns the folder. The helper survives this app's exit: it is started
    outside the app's job object (src/utils/process_guard.py)."""
    reason = app_folder_removable(folder)
    if reason:
        raise RuntimeError(reason)
    folder = os.path.normpath(folder or os.path.dirname(sys.executable))
    script = Path(tempfile.gettempdir()) / "unitreg_uninstall.cmd"
    script.write_text(
        "@echo off\r\n"
        "set tries=0\r\n"
        ":again\r\n"
        f'rmdir /s /q "{folder}" 2>nul\r\n'
        f'if not exist "{folder}" goto done\r\n'
        "set /a tries+=1\r\n"
        "if %tries% geq 30 goto done\r\n"
        "ping -n 2 127.0.0.1 >nul\r\n"
        "goto again\r\n"
        ":done\r\n"
        '(goto) 2>nul & del "%~f0"\r\n',
        encoding="ascii",
    )
    flags = 0x08000000 | 0x01000000  # CREATE_NO_WINDOW | CREATE_BREAKAWAY_FROM_JOB
    # cwd must not be the app folder (the exe runs there): a process whose cwd is a folder locks it.
    subprocess.Popen(["cmd.exe", "/c", str(script)], creationflags=flags, close_fds=True, cwd=tempfile.gettempdir(),
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    logger.info("The app folder will be deleted after exit: %s", folder)
    return folder
