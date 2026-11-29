"""Keep browser open (Playwright, browser shown, default on): when a run ends the browser stays
open and logged in; the next run or leaving the app closes it.

    venv\\Scripts\\python -m unittest tests/test_keep_browser.py
"""

import threading
import time
import unittest

from tests.test_plan_runner import SERVER, RunnerCase, course, plan  # noqa: F401 - sets UTAR_BASE_URL first

from src.mock_server import expire_next  # noqa: E402
from src.scrapers import playwright_scraper  # noqa: E402
from src.scrapers.playwright_scraper import PlaywrightScraper, close_kept_browser  # noqa: E402
from src.services.plan_runner import PlanRunner, StatusBoard  # noqa: E402
from src.utils import browser_setup  # noqa: E402

CHROMIUM = browser_setup.chromium_status()["installed"]
REGISTRATION_PAGE = "studentRegistrationSurvey.jsp"


def factory(method, headless):
    """Real Playwright scraper. The runner is told the browser is shown (headless=False) so it
    keeps it open; the test browser itself stays invisible."""
    created = factory.created
    scraper = PlaywrightScraper()
    scraper.set_headless_mode(True)
    created.append(scraper)
    return scraper


factory.created = []


class OptionTests(unittest.TestCase):
    def runner(self, method="Playwright", headless=False, **options):
        return PlanRunner([plan("Plan A", course("MOCK1001", L=[1]))], method=method, headless=headless,
                          options=options, board=StatusBoard())

    def test_default_is_on_for_a_shown_playwright_browser(self):
        self.assertTrue(self.runner().keep_browser_open)

    def test_can_be_turned_off(self):
        self.assertFalse(self.runner(keep_browser_open=False).keep_browser_open)

    def test_off_when_the_browser_is_hidden_or_not_playwright(self):
        self.assertFalse(self.runner(headless=True).keep_browser_open)
        self.assertFalse(self.runner(method="BeautifulSoup").keep_browser_open)


@unittest.skipUnless(CHROMIUM, "Playwright Chromium is not installed")
class KeepOpenTests(RunnerCase):
    def setUp(self):
        super().setUp()
        factory.created = []
        close_kept_browser()

    def tearDown(self):
        close_kept_browser()

    def make_runner(self, **options):
        return PlanRunner([plan("Plan A", course("MOCK1001", L=[1], T=[1]))], method="Playwright",
                          headless=False, options=options, board=StatusBoard(), scraper_factory=factory)

    def assert_open_and_logged_in(self):
        scraper = factory.created[-1]
        self.assertIn(scraper, playwright_scraper._KEPT)
        self.assertIsNotNone(scraper.page)
        self.assertTrue(scraper.is_logged_in())
        self.assertNotIn("sessionExpired", scraper.page.url)
        self.assertEqual(len(scraper.context.pages), 1)

    def test_browser_stays_open_and_logged_in_after_a_finished_run(self):
        runner = self.make_runner()
        runner.run("2103370", "pw")
        self.assertEqual(runner.board.snapshot()["phase"], "complete")
        self.assert_open_and_logged_in()

    def test_browser_is_closed_when_the_option_is_off(self):
        runner = self.make_runner(keep_browser_open=False)
        runner.run("2103370", "pw")
        self.assertIsNone(factory.created[-1].page)
        self.assertEqual(playwright_scraper._KEPT, [])

    def test_browser_stays_logged_in_after_stop(self):
        runner = self.make_runner(start_at=time.time() + 60)  # logs in early, then waits for the start
        thread = threading.Thread(target=runner.run, args=("2103370", "pw"), daemon=True)
        thread.start()
        deadline = time.time() + 30
        while runner.board.snapshot()["phase"] != "scheduled" and time.time() < deadline:
            time.sleep(0.2)
        self.assertEqual(runner.board.snapshot()["phase"], "scheduled")
        runner.cancel()
        thread.join(30)
        self.assertFalse(thread.is_alive())
        self.assertEqual(runner.board.snapshot()["phase"], "cancelled")
        self.assert_open_and_logged_in()

    def test_session_that_ended_is_logged_in_again(self):
        scraper = PlaywrightScraper()
        scraper.set_headless_mode(True)
        scraper.login("2103370", "pw")
        expire_next(SERVER, REGISTRATION_PAGE, "js")  # the portal ended the session
        try:
            self.assertTrue(scraper.park())
            self.assertTrue(scraper.is_logged_in())
            self.assertNotIn("sessionExpired", scraper.page.url)
        finally:
            close_kept_browser()

    def test_extra_tabs_are_closed_when_parking(self):
        scraper = PlaywrightScraper()
        scraper.set_headless_mode(True)
        scraper.login("2103370", "pw")
        scraper._owner.call(lambda: scraper.context.new_page())
        try:
            self.assertTrue(scraper.park())
            self.assertEqual(len(scraper.context.pages), 1)
        finally:
            close_kept_browser()

    def test_next_run_closes_the_old_browser(self):
        first = self.make_runner()
        first.run("2103370", "pw")
        old = factory.created[-1]
        self.assertIn(old, playwright_scraper._KEPT)
        second = self.make_runner()
        second.run("2103370", "pw")
        self.assertIsNone(old.page)
        self.assertNotIn(old, playwright_scraper._KEPT)
        self.assert_open_and_logged_in()

    def close_window(self, scraper):
        scraper._owner.call(lambda: scraper.browser.close())  # what the user's X button does

    def wait_for(self, condition, timeout=30):
        deadline = time.time() + timeout
        while time.time() < deadline and not condition():
            time.sleep(0.1)
        self.assertTrue(condition())

    def test_window_closed_while_waiting_for_registration_to_open_stops_the_run(self):
        SERVER.registration_open = False  # the portal shows no registration form: the run keeps looking
        self.addCleanup(setattr, SERVER, "registration_open", True)
        runner = self.make_runner()
        runner.open_check_seconds = 0.5
        thread = threading.Thread(target=runner.run, args=("2103370", "pw"), daemon=True)
        thread.start()
        self.wait_for(lambda: runner.board.snapshot()["phase"] == "waiting_open")
        self.close_window(factory.created[-1])
        thread.join(30)
        self.assertFalse(thread.is_alive())
        status = runner.board.snapshot()
        self.assertEqual(status["phase"], "error")
        self.assertEqual(status["message"], "The browser was closed. Press Start registration to try again.")
        self.assertEqual(status["error_kind"], "browser_closed")
        self.assertFalse(status["running"])
        self.assertIsNone(factory.created[-1].page)  # a dead browser is cleaned up, not kept
        self.assertEqual(playwright_scraper._KEPT, [])

    def test_scheduled_run_opens_a_new_browser_just_before_the_start(self):
        runner = self.make_runner(start_at=time.time() + 9)
        runner.prelogin_seconds = 60  # log in at once
        runner.relogin_seconds = 4
        runner.run("2103370", "pw")
        self.assertEqual(runner.board.snapshot()["phase"], "complete")
        self.assertEqual(len(factory.created), 2)  # the early browser was closed, a new one opened
        self.assertIsNone(factory.created[0].page)
        self.assert_open_and_logged_in()

    def test_window_closed_while_waiting_for_a_scheduled_start_is_replaced(self):
        runner = self.make_runner(start_at=time.time() + 9)
        runner.prelogin_seconds = 60
        runner.relogin_seconds = 4
        thread = threading.Thread(target=runner.run, args=("2103370", "pw"), daemon=True)
        thread.start()
        self.wait_for(lambda: factory.created and factory.created[0].page is not None
                      and runner.board.snapshot()["phase"] == "scheduled")
        self.close_window(factory.created[0])
        thread.join(40)
        self.assertFalse(thread.is_alive())
        self.assertEqual(runner.board.snapshot()["phase"], "complete")
        self.assertEqual(len(factory.created), 2)
        self.assert_open_and_logged_in()

    def test_close_kept_browser_closes_it(self):
        runner = self.make_runner()
        runner.run("2103370", "pw")
        scraper = factory.created[-1]
        close_kept_browser()
        self.assertIsNone(scraper.page)
        self.assertEqual(playwright_scraper._KEPT, [])


if __name__ == "__main__":
    unittest.main()
