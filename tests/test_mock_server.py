import threading
import unittest
from http.server import ThreadingHTTPServer

import requests

from src.mock_server import MockHandler


def log_in(session, base_url, student_id="2103370"):
    """Log in the way a browser does: login page (session cookie), then the form."""
    session.get(f"{base_url}/login.jsp")
    return session.post(f"{base_url}/loginProSurvey.jsp", data={
        "preKap": "mock-prekap", "reqFregkey": student_id, "reqPassword": "pw", "kaptchafield": "mock",
    })


class MockServerTests(unittest.TestCase):
    def setUp(self):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), MockHandler)
        self.server.daemon_threads = True
        self.server.base_path = "/portal/courseRegStu"
        self.server.scenario = "success"
        self.server.delay = 0
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base_url = f"http://127.0.0.1:{self.server.server_port}{self.server.base_path}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)

    def test_login_and_unit_lookup_pages_match_scraper_contract(self):
        session = requests.Session()
        login = session.get(f"{self.base_url}/login.jsp")
        self.assertIn('form name="frmParam"', login.text)
        landed = log_in(session, self.base_url)
        self.assertIn("Log Out", landed.text)

        unit = session.post(
            f"{self.base_url}/registration/registerUnitSurvey.jsp",
            data={"reqUnit": "MOCK1001"},
        )
        self.assertIn('name="reqFregkey"', unit.text)
        self.assertIn('name="reqMid"', unit.text)

    def test_register_fail_scenario_returns_failure_message(self):
        self.server.scenario = "register-fail"
        session = requests.Session()
        log_in(session, self.base_url)
        response = session.post(f"{self.base_url}/registration/registerUnitProSurvey.jsp")
        self.assertIn("Please select a valid class combination", response.text)


    # --- real response shapes (recorded 2026-11/12, see docs/KNOWLEDGE.md) ---
    def _session(self):
        session = requests.Session()
        log_in(session, self.base_url)
        return session

    def _mid(self, session, unit, slot_type, group):
        from bs4 import BeautifulSoup
        page = session.post(f"{self.base_url}/registration/registerUnitSurvey.jsp", data={"reqUnit": unit}).text
        for row in BeautifulSoup(page, "html.parser").find_all("tr"):
            cells = [cell.get_text(strip=True) for cell in row.find_all("td", recursive=False)]
            box = row.find("input", {"name": "reqMid"})
            if box and cells[1:3] == [slot_type, str(group)]:
                return box["value"]
        return None

    def _add(self, session, unit, *classes):
        mids = [self._mid(session, unit, kind, group) for kind, group in classes]
        return session.post(f"{self.base_url}/registration/registerUnitProSurvey.jsp",
                            data={"reqUnit": unit, "act": "insert", "reqMid": mids}, allow_redirects=False)

    def test_add_redirects_with_insert_success_and_ids_are_numeric(self):
        session = self._session()
        answer = self._add(session, "MOCK1001", ("L", 1), ("T", 1))
        self.assertEqual(answer.status_code, 302)
        self.assertTrue(answer.headers["Location"].endswith("?message=insert-success"))
        self.assertEqual(self.server.registered["MOCK1001"]["classes"], {"L": 1, "T": 1})
        self.assertTrue(self._mid(session, "MOCK1002", "L", 1).isdigit())

    def test_delete_redirects_with_drop_success(self):
        from bs4 import BeautifulSoup
        session = self._session()
        self._add(session, "MOCK1001", ("L", 1))
        landing = session.get(f"{self.base_url}/registration/studentRegistrationSurvey.jsp").text
        reg_id = BeautifulSoup(landing, "html.parser").find("input", {"name": "reqRegId"})["value"]
        answer = session.post(f"{self.base_url}/registration/registerUnitProSurvey.jsp",
                              data={"act": "drop", "reqRegId": reg_id}, allow_redirects=False)
        self.assertEqual(answer.status_code, 302)
        self.assertTrue(answer.headers["Location"].endswith("?message=drop-success"))
        self.assertEqual(self.server.registered, {})

    def test_change_class_says_updated_successfully(self):
        import re
        session = self._session()
        self._add(session, "MOCK1001", ("L", 1), ("T", 1))
        landing = session.get(f"{self.base_url}/registration/studentRegistrationSurvey.jsp").text
        change_id = re.search(r"changeClass\('(\d+)'\)", landing).group(1)
        page = session.post(f"{self.base_url}/registration/changeClassSurvey.jsp", data={"reqRGSid": change_id}).text
        self.assertIn("Current Class", page)
        self.assertIn("Other Classes", page)
        new_mid = re.search(r'name="reqNewMid" value="(\d+)"', page).group(1)
        done = session.post(f"{self.base_url}/registration/changeClassProSurvey.jsp",
                            data={"reqRGSid": change_id, "reqNewMid": new_mid, "act": "update"})
        self.assertEqual(done.status_code, 200)
        self.assertIn("Updated Successfully", done.text)
        self.assertNotEqual(self.server.registered["MOCK1001"]["classes"]["L"], 1)

    def test_rejected_add_is_http_200_with_an_alert(self):
        session = self._session()
        self.server.full_slots.add(("MOCK1001", "L", 1))
        self.assertIsNone(self._mid(session, "MOCK1001", "L", 1))  # a full class has no checkbox
        self.server.registered["MOCK1002"] = {"name": "X", "credit": 3.0, "classes": {"L": 1}}
        self.server.slot_times[("MOCK1002", "L", 1)] = ("Mon", 9, 2)
        self.server.slot_times[("MOCK1001", "T", 1)] = ("Mon", 10, 1)
        answer = self._add(session, "MOCK1001", ("T", 1))
        self.assertEqual(answer.status_code, 200)
        self.assertIn("time of selected units are clashed", answer.text)

    def test_unknown_unit_gives_no_record_found(self):
        session = self._session()
        self.server.unknown_units.add("ZZZZ9999")
        page = session.post(f"{self.base_url}/registration/registerUnitSurvey.jsp", data={"reqUnit": "ZZZZ9999"}).text
        self.assertIn("No Record Found!!!", page)
        self.assertIn("Course is not found in your programme structure", page)


    def test_dead_session_redirects_reads_and_writes_to_the_two_real_pages(self):
        plain = requests.Session()
        read = plain.get(f"{self.base_url}/registration/studentRegistrationSurvey.jsp")
        write = plain.post(f"{self.base_url}/registration/registerUnitProSurvey.jsp", data={"act": "insert"})
        schedule = plain.get(f"{self.base_url}/schedule/masterSchedule.jsp?reqCPage=1")
        self.assertIn("/sessionExpiredSurvey.jsp", read.text)
        self.assertIn("/sessionExpired.jsp", write.text)
        self.assertIn("/sessionExpired.jsp", schedule.text)
        self.assertEqual(read.status_code, 200)

    def test_logout_ends_the_session_with_a_redirect_to_login(self):
        session = self._session()
        answer = session.get(f"{self.base_url}/logoutSurvey.jsp", allow_redirects=False)
        self.assertEqual((answer.status_code, answer.headers["Location"]), (302, "login.jsp"))
        after = session.get(f"{self.base_url}/registration/studentRegistrationSurvey.jsp")
        self.assertIn("sessionExpired", after.text)

    def test_master_schedule_lists_a_unit_without_seats_and_empty_pages(self):
        session = self._session()
        page = session.get(f"{self.base_url}/schedule/masterSchedule.jsp?reqCPage=1&reqUnit=MOCK1001").text
        self.assertIn("MOCK1001 - MOCK COURSE MOCK1001 [3.00]", page)
        self.assertNotIn("Avail", page.split('name="frmSummary"')[1])
        empty = session.get(f"{self.base_url}/schedule/masterSchedule.jsp?reqCPage=99").text
        self.assertIn("No record found!!!", empty)
        posted = session.post(f"{self.base_url}/schedule/masterScheduleSurvey.jsp",
                              data={"act": "view", "reqUnit": "MOCK1002"}).text
        self.assertIn("MOCK1002", posted)


    def test_closed_registration_answers_like_the_real_portal(self):
        session = self._session()
        self.server.registered["MOCK1001"] = {"name": "X", "credit": 3.0, "classes": {"L": 1}}
        self.server.registration_open = False
        landing = session.get(f"{self.base_url}/registration/studentRegistrationSurvey.jsp").text
        self.assertIn("Registration is closed", landing)
        self.assertNotIn('name="Register"', landing)
        self.assertNotIn("MOCK1001", landing)       # no registered list while closed
        self.assertIn("Total Registered Credit Hour", landing)
        lookup = session.post(f"{self.base_url}/registration/registerUnitSurvey.jsp", data={"reqUnit": "MOCK1001"},
                              allow_redirects=False)
        self.assertEqual((lookup.status_code, lookup.headers["Location"].rsplit("/", 1)[-1]),
                         (302, "studentRegistrationSurvey.jsp"))
        pro = f"{self.base_url}/registration/registerUnitProSurvey.jsp"
        add = session.post(pro, data={"act": "insert", "reqUnit": "MOCK1002", "reqMid": "1"}, allow_redirects=False)
        self.assertEqual((add.status_code, add.headers["Location"].rsplit("/", 1)[-1]), (302, "studentRegistrationSurvey.jsp"))
        drop = session.post(pro, data={"act": "drop", "reqRegId": "1"}, allow_redirects=False)
        self.assertTrue(drop.headers["Location"].endswith("?message=drop-success"))
        self.assertEqual(list(self.server.registered), ["MOCK1001"])   # nothing changed


if __name__ == "__main__":
    unittest.main()
