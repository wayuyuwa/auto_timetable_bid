"""Build src/mock_templates/*.html from masked real-portal pages (docs/portal-samples/record, kept local, not in git).

    venv\\Scripts\\python tools/make_mock_templates.py

Each template is a real page with its dynamic parts replaced by {{PLACEHOLDERS}} that src/mock_pages.py fills.
The real host is rewritten to {{BASE}}/{{PORTAL}} so a browser run against the mock never reaches UTAR.
The output holds no student data (the samples are masked and the dynamic parts are cut out). Re-run only
when new samples are recorded; the generated templates are what is committed.
"""

import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REC = os.path.join(ROOT, "docs", "portal-samples", "record")
OUT = os.path.join(ROOT, "src", "mock_templates")

SOURCES = {
    # name: (sample file, what it is)
    "landing": ("bs/011_GET_studentRegistrationSurvey_jsp.body.html", "registration page with the registered courses"),
    "register": ("batch_a/027_POST_registerUnitSurvey_jsp.body.html", "unit lookup page with class rows"),
    "schedule": ("batch_a/036_GET_masterSchedule_jsp.body.html", "master schedule (course timetable preview)"),
    "change": ("switch_bs/011_POST_changeClassSurvey_jsp.body.html", "change class page"),
}


def read(name):
    with open(os.path.join(REC, SOURCES[name][0]), encoding="utf-8") as file:
        return file.read()


def common(html):
    html = html.replace("https://unitreg.utar.edu.my/portal/courseRegStu", "{{BASE}}")
    html = html.replace("http://unitreg.utar.edu.my/portal/courseRegStu", "{{BASE}}")
    html = html.replace("https://unitreg.utar.edu.my/portal", "{{PORTAL}}")
    html = html.replace("http://unitreg.utar.edu.my/portal", "{{PORTAL}}")
    html = html.replace("NAME MASKED", "{{USER_NAME}}").replace("00AAA00000", "{{LONG_ID}}")
    html = html.replace("<PASSWORD>", "{{NRIC}}").replace("000000-00-0000", "{{NRIC}}")
    html = html.replace('value="0000000"', 'value="{{STUDENT_ID}}"')
    return html


def cut(html, start_marker, end_marker, placeholder, include_end=False, start_from=0):
    a = html.index(start_marker, start_from)
    b = html.index(end_marker, a)
    if include_end:
        b += len(end_marker)
    return html[:a] + placeholder + html[b:]


def landing():
    html = read("landing")
    html = cut(html, '<table id="tblGrid"', "</table>", "{{TBLGRID}}", include_end=True)
    form = html.index('<form name="frmSummary"')
    first_block = html.index('<tr valign="middle">', form)
    confirm = re.search(r'<tr align="center">\s*<td colspan="13"><BR>\s*<input type="button" name="Submit" value="Confirm Delete"', html[first_block:])
    confirm_at = first_block + confirm.start()
    confirm_end = html.index("</tr>", confirm_at) + 5
    html = html[:first_block] + "{{REGISTERED_BLOCKS}}" + "{{CONFIRM_DELETE_ROW}}" + html[confirm_end:]
    # where the portal shows the result of a delete / add (after the redirect) is not on the page: none to place
    return common(html)


def register():
    html = read("register")
    form_start = html.index('<form name="frmSummary"')
    form_end = html.index("</form>", form_start) + len("</form>")
    html = html[:form_start] + "{{SUMMARY_FORM}}" + html[form_end:]
    html = html.replace('value="UBMM2723"', 'value="{{UNIT}}"')
    html = html.replace("OPERATIONS MANAGEMENT", "{{UNIT_NAME}}")
    needs = re.search(r'<BR><div align="center"><h2><font class="red">\*</font> This course needs[^<]*</h2></div>', html)
    html = html.replace(needs.group(0), "{{COURSE_NEEDS}}")  # real hint line: which class types are required
    marker = '<script language="javascript">\n\tdocument.frmParam.reqUnit.focus();'
    if marker not in html:
        marker = re.search(r'<script language="javascript">\s*document\.frmParam\.reqUnit\.focus\(\);', html).group(0)
    html = html.replace(marker, "{{ALERT_SCRIPT}}" + marker, 1)
    return common(html)


def change():
    html = read("change")
    form_start = html.index('<form name="frmSummary"')
    form_end = html.index("</form>", form_start) + len("</form>")
    html = html[:form_start] + "{{DONE_MESSAGE}}{{CHANGE_FORM}}" + html[form_end:]
    return common(html)


def schedule():
    html = read("schedule")
    start = html.index("<tr><td class='normalTbl-sub3header'")
    end = html.index("</form>", start)
    html = html[:start] + "{{SCHEDULE_ROWS}}" + html[end:]
    html = html.replace('name="reqCPage" value="1"', 'name="reqCPage" value="{{PAGE}}"')
    html = html.replace('value="UBMM2723"', 'value="{{UNIT}}"')
    return common(html)


def main():
    os.makedirs(OUT, exist_ok=True)
    for name, build in (("landing", landing), ("register", register), ("change", change), ("schedule", schedule)):
        html = build()
        problems = [token for token in ("utar.edu.my", "MASKED", "<PASSWORD>") if token in html]
        if problems:
            sys.exit(f"{name}: left in the template: {problems}")
        with open(os.path.join(OUT, f"{name}.html"), "w", encoding="utf-8", newline="\n") as file:
            file.write(html)
        print(f"{name}.html  {len(html):6d} bytes  placeholders: {sorted(set(re.findall(r'{{([A-Z_]+)}}', html)))}")


if __name__ == "__main__":
    main()
