"""Pages of the mock portal, filled into real-portal templates (src/mock_templates, made by
tools/make_mock_templates.py from masked recordings). Only data is substituted; the markup,
scripts and quirks (such as the malformed course header row) are the real ones."""

import html
import os
import re

TEMPLATE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "mock_templates")
_cache = {}

STUDENT_ID = "2103370"
LONG_ID = "00AAA00000"
USER_NAME = "MOCK STUDENT"
HEADER_CELLS = ("No", "Type", "Group", "Mode", "Class Size", "Day", "Time", "Hour", "Week", "Room")


def template(name):
    if name not in _cache:
        with open(os.path.join(TEMPLATE_DIR, f"{name}.html"), encoding="utf-8") as file:
            _cache[name] = file.read()
    return _cache[name]


def fill(name, base, **values):
    """Template `name` with {{KEY}} replaced; unknown keys stay empty."""
    values = {"BASE": base, "PORTAL": base.rsplit("/", 1)[0], "STUDENT_ID": STUDENT_ID,
              "LONG_ID": LONG_ID, "USER_NAME": USER_NAME, "NRIC": "000000-00-0000", **values}
    return re.sub(r"{{([A-Z_]+)}}", lambda m: str(values.get(m.group(1), "")), template(name))


def tbl_grid(max_credit, total, register_button, lookup_form):
    """The student summary table of the registration page."""
    button = (
        '<div align="center"><input type="button" name="Register" value="Register Course" class="button" '
        "onclick=\"javascript:window.location.href='registerUnitSurvey.jsp'\"></div>" if register_button else ""
    )
    return f"""<table id="tblGrid" width="70%" class="normal">
<tr align="left"><td class="normalTbl-subheader" width="40%">Name</td><td colspan="3">{USER_NAME}</td></tr>
<tr align="left"><td class="normalTbl-subheader">ID </td><td>{LONG_ID} </td><td class="normalTbl-subheader">NRIC.</td><td>000000-00-0000</td></tr>
<tr align="left"><td class="normalTbl-subheader">Student ID</td><td>{STUDENT_ID}</td></tr>
<tr align="left"><td class="normalTbl-subheader">Maximum Credit Hour</td><td colspan="3">{max_credit}</td></tr>
<tr align="left"><td class="normalTbl-subheader">Total Registered Credit Hour</td><td colspan="3"><strong>{total}</strong></td></tr>
<tr align="center"><td colspan="4">{button}{lookup_form}</td></tr>
</table>"""


def course_block(code, name, credit, reg_id, rows):
    """Registered course: header row (with the real page's stray closing tags) and its class rows.
    rows: [(no, type, group, size, day, time, hours, room, change_id)]"""
    out = [
        '<tr valign="middle">\n'
        f'<td class="normalTbl-sub3header" colspan="9">{code} - {html.escape(name)} | Credit Hour : {credit}  | '
        '<span class="red"><b>Register - Pending for Billing</b></span></td>'
        '<td align="right" class="normalTbl-sub3header" colspan="2">Delete :'
        f'<input type="checkbox" id  = "reqRegId" name="reqRegId" value="{reg_id}"></tr></td></tr>'
    ]
    for no, slot_type, group, size, day, time, hours, room, change_id in rows:
        out.append(
            f"""<tr align="center"  onMouseOver="onSelectLine(this,'subRow_{reg_id}|{change_id}','#f7f7e7')" onMouseOut="onSelectLine(this,'subRow_{reg_id}|{change_id}','#FFFFFF')">
<td >{no}</td><td >{slot_type}</td><td >{group}</td><td >Physical</td><td >{size}</td>
<td>{day}</td><td>{time}</td><td>{hours}</td><td>1-14</td><td>{room}</td>
<td  align="center"><img src="../images/ed.gif" onMouseOver="this.style.cursor='pointer'" onClick="changeClass('{change_id}')">&nbsp;</td>
</tr>"""
        )
    return "\n".join(out)


CONFIRM_DELETE_ROW = ('<tr align="center"><td colspan="13"><BR> <input type="button" name="Submit" '
                      'value="Confirm Delete" class="button" onClick="onSubmitClick()"></td></tr>')


def summary_form(unit, hidden_extra, header_cells, rows_html, button_label="Add", action="registerUnitProSurvey.jsp"):
    """frmSummary of the lookup page: hidden fields, header, class rows, Add button."""
    head = "".join(f'<td class="normalTbl-subheader">{cell}</td>' for cell in header_cells)
    return f"""<form name="frmSummary" action="{action}" method="post">
<input type="hidden" name="reqUnit" value="{unit}">
<input type="hidden" id="reqSid" name="reqSid" value="mock-sid">
<input type="hidden" id="reqSession" name="reqSession" value="202701">
<input type="hidden" name="reqFregkey" value="{STUDENT_ID}">
<input type="hidden" name="reqPaperType" value="M">
<input type="hidden" name="reqWithClass" value="Y">
<input type="hidden" name="act" value="insert">{hidden_extra}
<div id="overviewSector">
<table width="90%" border="0" align="center" cellpadding="0" cellspacing="0" class="normal">
<tr align="center">{head}</tr>
{rows_html}
<tr align="center"><td colspan="14"><BR>
<input type="button" name="Submit" value="{button_label}" class="button" onClick="onSubmitClick()"></td></tr>
</table></div></form>"""


def alert_script(message):
    return f'<script language="javascript">\n alert({message!r})\n</script>'


def inject(page, extra):
    """Put `extra` just before the closing body tag (the real pages end in upper-case </BODY>)."""
    index = page.lower().rfind("</body>")
    return page + extra if index < 0 else page[:index] + extra + page[index:]


CLOSED_NOTICE = (
    '<div align="center"><BR><font class="red"><h2>Registration is closed</h2></font>'
    '<font class="red"><h2>Duration : 10/12/2026 14:00:00 - 11/12/2026 17:00:00 </h2></font></div>'
)
