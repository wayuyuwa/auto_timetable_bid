"""The real registration page has a "Register Course" button that opens the unit-code box.
The app must press it (the user did by hand). The plain mock page has the box directly.

    venv\\Scripts\\python -m unittest tests/test_register_button.py
"""

import os
import unittest

from tests.test_plan_runner import SERVER, RunnerCase, course  # noqa: F401 - sets UTAR_BASE_URL first

from src.scrapers.playwright_scraper import PlaywrightScraper  # noqa: E402
from src.utils import browser_setup  # noqa: E402

CHROMIUM = browser_setup.chromium_status()["installed"]


@unittest.skipUnless(CHROMIUM, "Playwright Chromium is not installed")
class RegisterButtonTests(RunnerCase):
    def scraper(self):
        scraper = PlaywrightScraper()
        scraper.set_headless_mode(True)
        scraper.login("2103370", "pw")
        self.addCleanup(scraper.cleanup)
        return scraper

    def test_the_page_really_has_the_button_and_no_unit_box(self):
        SERVER.two_step_register = True
        scraper = self.scraper()

        def look():  # Playwright objects belong to the scraper's own thread
            page = scraper.page
            page.goto(os.environ["UTAR_BASE_URL"] + "/registration/studentRegistrationSurvey.jsp")
            return page.locator("input[name=Register]").count(), page.locator("input#reqUnit").count()

        self.assertEqual(scraper._owner.call(look), (1, 0))

    def test_a_bid_presses_the_button_first(self):
        SERVER.two_step_register = True
        scraper = self.scraper()
        text, ok = scraper.register_courses([course("MOCK1001", L=[1])])
        self.assertTrue(ok, text)
        self.assertIn("MOCK1001", SERVER.registered)

    def test_slots_are_read_through_the_button_too(self):
        SERVER.two_step_register = True
        scraper = self.scraper()
        self.assertTrue(scraper.get_unit_slots("MOCK1001"))

    def test_a_page_with_the_box_already_there_still_works(self):
        SERVER.two_step_register = False
        scraper = self.scraper()
        text, ok = scraper.register_courses([course("MOCK1001", L=[1])])
        self.assertTrue(ok, text)


    def test_a_fee_confirm_box_during_the_lookup_is_accepted(self):
        """MPU34182 and a few others ask "additional fee ... Proceed?" before the lookup; unanswered it is
        dismissed (= Cancel) and no class list comes."""
        SERVER.two_step_register = True
        SERVER.fee_confirm = True
        scraper = self.scraper()
        self.assertTrue(scraper.get_unit_slots("MOCK1001"))
        text, ok = scraper.register_courses([course("MOCK1001", L=[1])])
        self.assertTrue(ok, text)
        self.assertIn("MOCK1001", SERVER.registered)


    def test_a_session_expired_alert_is_not_taken_for_a_success(self):
        """The page's 360 s timer alerts "Session Expired !!!" and logs out: if that alert is read as the bid answer, it must not count as done."""
        from src.scrapers.playwright_scraper import SessionExpired

        class Page:  # the portal answered with the alert but the browser has not moved on yet
            url = "https://portal/registration/registerUnitProSurvey.jsp"

            def wait_for_load_state(self, *args, **kwargs):
                pass

        scraper = PlaywrightScraper()
        scraper._session_gone = lambda page, deep=True: False
        with self.assertRaises(SessionExpired):
            scraper._bid_answer(Page(), course("MOCK1001", L=[1]), ["Session Expired !!!"])


if __name__ == "__main__":
    unittest.main()
