"""Safety net: tests must never reach the real UTAR portal.

Importing the app before tests.test_plan_runner has started the mock server makes the app read the real
address (config reads UTAR_BASE_URL once, at import). Until a test module sets the mock address, point
everything at a closed local port, so a wrongly ordered import fails loudly instead of calling UTAR.
"""

import os

os.environ.setdefault("UTAR_BASE_URL", "http://127.0.0.1:9/portal/courseRegStu")
