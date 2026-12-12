"""The real registered-courses header row ends with "</tr></td></tr>". A browser repairs it, html.parser does not,
so the BeautifulSoup path used to lose the classes of some courses (and then saw no timetable clash).

    venv\\Scripts\\python -m unittest tests/test_registered_parse.py
"""

import unittest

from src.scrapers.html_parser import parse_registered_courses

HEADER = ('<tr valign="middle"><td class="normalTbl-sub3header" colspan="9">{code} - {name} [FICT] | Credit Hour : 2.0 | '
          '<span class="red"><b>Register - Pending for Billing</b></span></td>'
          '<td align="right" colspan="2">Delete :<input type="checkbox" id = "reqRegId" name="reqRegId" value="{rid}"></tr></td></tr>')
CLASS_ROW = ('<tr align="center"><td>1</td><td>L</td><td>1</td><td>Physical</td><td>157</td>'
             '<td>Thu</td><td>12:00 PM - 02:00 PM</td><td>2.0</td><td>1-14</td><td>LDK2</td>'
             '<td align="center"><img src="ed.gif" onClick="changeClass(\'8940528004\')">&nbsp;</td></tr>')


class RegisteredParseTests(unittest.TestCase):
    def test_classes_survive_the_malformed_header_row(self):
        # As on the real page: each course block sits in a table inside a cell of the page's outer table.
        block = "<table><tr><td><table>{}</table></td></tr></table>"
        html = ("<html><body><form name='frmSummary'>"
                + block.format(HEADER.format(code="MPU3152", name="ETIKA", rid="1") + CLASS_ROW)
                + block.format(HEADER.format(code="UCCD1024", name="DATA", rid="2") + CLASS_ROW)
                + "</form></body></html>")
        courses = parse_registered_courses(html)
        self.assertEqual([c["code"] for c in courses], ["MPU3152", "UCCD1024"])
        for course in courses:
            self.assertEqual(len(course["classes"]), 1, course["code"])
            self.assertEqual(course["classes"][0]["sessions"][0]["day"], "Thu")
            self.assertEqual(course["classes"][0]["rgsid"], "8940528004")


if __name__ == "__main__":
    unittest.main()
