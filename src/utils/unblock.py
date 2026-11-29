"""Remove Windows' "downloaded from the internet" mark from the app's own DLLs.

A zip downloaded in a browser marks every file inside it (an NTFS stream called Zone.Identifier).
.NET refuses to load a marked DLL, so the window library (pythonnet) fails at start with
"Failed to resolve Python.Runtime.Loader.Initialize". This does what PowerShell's Unblock-File does,
for the files that ship inside the app folder only. It runs before the window library loads.
"""

import os
import sys

from .logger import setup_logger

logger = setup_logger(__name__)

MARK = ":Zone.Identifier"


def unblock_folder(folder, extensions=(".dll",)) -> int:
    """Remove the mark from every matching file under `folder`. Returns how many marks were removed."""
    removed = 0
    for root, _dirs, files in os.walk(folder):
        for name in files:
            if name.lower().endswith(extensions):
                try:
                    os.remove(os.path.join(root, name) + MARK)
                    removed += 1
                except OSError:
                    pass  # no mark on this file (the usual case), or it cannot be changed
    return removed


def unblock_bundle() -> int:
    """Packaged Windows app only: unblock the app's own folder. Safe to call every start."""
    if sys.platform != "win32" or not getattr(sys, "frozen", False):
        return 0
    folder = getattr(sys, "_MEIPASS", os.path.dirname(sys.executable))
    removed = unblock_folder(folder)
    if removed:
        logger.info("Removed the downloaded-from-the-internet mark from %s file(s)", removed)
    return removed
