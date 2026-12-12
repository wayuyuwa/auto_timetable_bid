"""Deterministic local UTAR-like server for integration testing."""

import argparse
import os
import re
import secrets
import threading
import time
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from src import mock_pages

# What the real portal answers when the session is missing or has ended (HTTP 200, short script;
# verified 2026-11-16: it lands on .../courseRegStu/sessionExpiredSurvey.jsp).
SESSION_EXPIRED_PAGE = "<script>window.parent.location.href='/portal/courseRegStu/sessionExpiredSurvey.jsp'</script>"
# Pages that work without a logged-in session; every other page needs one.
OPEN_PAGES = {"login.jsp", "Kaptcha.jpg", "loginProSurvey.jsp", "indexSurvey.jsp", "sessionExpiredSurvey.jsp",
              "sessionExpired.jsp", "logoutSurvey.jsp", "logoutBeforeSurvey.jsp"}
DAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat")
SLOT_TYPES = ("L", "T", "P")
CLASH_MESSAGE = (
    "Insert failed, the time of selected units are clashed with the other "
    "registered units, please verify"
)  # exact text the real portal returns in a script alert


def ensure_state(server):
    """Attach mutable mock state to a server (idempotent).

    registered   : {code: {"name", "credit", "classes": {type: group}}}
    full_slots   : {(code, type, group)} rendered with Avail 0 and no checkbox
    slot_times   : {(code, type, group): (day, start_hour, hours)} overrides
    unknown_units: unit codes that return no slots
    expire_rules : {path suffix: {"mode", "times"}} one-shot failures, see expire_next()
    sessions     : {JSESSIONID: {"user", "alive", "seen"}}; active_by_user: {student id: JSESSIONID}
    passids      : {token: {"sid", "visits"}} one-time login addresses (indexSurvey.jsp?passid=)
    require_session / single_session / session_timeout: how real the sessions are (see below)
    hits         : Counter of requests per page name (every request, answered or not)
    processed_submits: bids that really reached the registration logic
    """
    if not hasattr(server, "registered"):
        server.registered = {}
        server.full_slots = set()
        server.slot_times = {}
        server.unknown_units = set()
        server.credits = {}
        server.ids = {}
        server.max_credit = 20
        server.expire_rules = {}
        server.sessions = {}
        server.active_by_user = {}
        server.passids = {}
        # Behaviour of the real portal (verified 2026-11-16, see docs/KNOWLEDGE.md): pages need the
        # JSESSIONID cookie of a logged-in session; a second login ends the first session.
        server.require_session = True
        # False: like the real portal while registration is closed (checked 2026-11-17) the registration
        # page and the unit lookup answer with the registered-courses page and no registration form.
        server.registration_open = True
        # True: like the real portal, the registration page only has a "Register Course" button;
        # the unit lookup box is on the page that button opens (registerUnitSurvey.jsp).
        server.two_step_register = False
        # True: the lookup form asks "additional fee ... Proceed to register?" (confirm) like the real portal does
        # for a few courses (MPU34182...); Cancel stops the lookup.
        server.fee_confirm = False
        server.single_session = True
        server.session_timeout = None  # idle seconds before a session ends; the real value is not measured
        server.hits = Counter()
        server.processed_submits = 0
        server.state_lock = threading.Lock()
    return server


def reset_state(server):
    """Forget registrations and overrides (use between test cases)."""
    ensure_state(server)
    for name in ("registered", "full_slots", "slot_times", "unknown_units", "credits", "expire_rules", "hits",
                 "sessions", "active_by_user", "passids"):
        getattr(server, name).clear()
    server.processed_submits = 0
    server.registration_open = True
    server.two_step_register = False
    server.fee_confirm = False
    return server


def expire_next(server, path_suffix, mode="js", times=1):
    """Make the next `times` requests whose path ends with `path_suffix` fail once.

    js            answer with the portal's "session expired" script (what the real portal does)
    loginpage     answer with the plain login page (HTTP 200, no "session expired" text)
    hang          answer only after server.delay seconds, without processing the request
    apply-then-js process the bid, then answer "session expired" (the answer was lost)
    """
    ensure_state(server).expire_rules[path_suffix] = {"mode": mode, "times": times}


def slot_time(server, code, slot_type, group):
    """(day, start_hour, hours) for a class. Defaults never clash for up to 9
    distinct numeric course suffixes; tests override via server.slot_times."""
    override = ensure_state(server).slot_times.get((code, slot_type, group))
    if override:
        return override
    digits = re.sub(r"\D", "", code)
    course_index = int(digits) % 9 if digits else 0
    index = course_index * 9 + SLOT_TYPES.index(slot_type) * 3 + (group - 1) % 3
    return DAYS[index % 6], 7 + index // 6, 1


def ident(server, key, start):
    """Stable numeric id (like the real portal's reqMid / reqRegId / changeClass ids) for a key."""
    with server.state_lock:
        ids = server.ids.setdefault(start, {})
        if key not in ids:
            ids[key] = start + len(ids) + 1
        return ids[key]


def key_of(server, start, number):
    """Reverse of ident(): the key behind an id, or None."""
    with server.state_lock:
        for key, value in server.ids.get(start, {}).items():
            if value == number:
                return key
    return None


MID, REG_ID, CHANGE_ID = 705000, 7000000, 8970000000


def format_time(start_hour, hours):
    def label(hour):
        meridiem = "AM" if hour % 24 < 12 else "PM"
        return f"{(hour - 1) % 12 + 1:02d}:00 {meridiem}"
    return f"{label(start_hour)} - {label(start_hour + hours)}"

# Stand-in for the portal's js/myPublicFunction.js (not recorded): the page scripts call checkIsCheckBox
# before submitting; like the portal it refuses a submit with nothing ticked.
PUBLIC_FUNCTION_JS = """function checkIsCheckBox(field) {
  if (!field) { return false; }
  var boxes = field.length === undefined ? [field] : field;
  for (var i = 0; i < boxes.length; i++) { if (boxes[i].checked) { return true; } }
  alert("Please select at least one record");
  return false;
}
"""

# Real sample captcha image so the OCR path runs against a genuine JPEG.
CAPTCHA_IMAGE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "utils", "ocr", "Kaptcha.jpg")

# Mirrors the structure of https://unitreg.utar.edu.my/portal/courseRegStu/login.jsp
# (form name/action, field names, relative captcha src, submit/reset buttons, validate()).
LOGIN_PAGE = """<!doctype html>
<html><head><script>
function validate(){{
  with(document.frmParam){{
    if(reqFregkey.value==''){{ alert("Please key in STUDENT ID"); reqFregkey.focus(); return false; }}
    if(reqPassword.value==''){{ alert("Please key in PASSWORD"); reqPassword.focus(); return false; }}
    if(kaptchafield.value!='undefined'){{
      if(kaptchafield.value==''){{ alert("Please key in the CODE shown"); kaptchafield.focus(); return false; }}
    }}
  }}
  document.frmParam._submit.disabled = true;
  return true;
}}
</script></head>
<body>
<form name="frmParam" action="loginProSurvey.jsp" method="post" onSubmit="return validate();">
<input type="hidden" name="preKap" value="mock-prekap">
<table>
<tr><td>Student ID :</td><td><input type="text" name="reqFregkey" maxlength="10" value=""></td></tr>
<tr><td>Password :</td><td><input type="password" name="reqPassword" maxlength="25" value=""></td></tr>
<tr><td>Code :</td><td><img width="170" src="../Kaptcha.jpg?tmp={tmp}">
<br><INPUT type="text" name="kaptchafield" value="" maxlength="5"></td></tr>
<tr><td colspan="2"><input type="submit" value="Login" name="_submit" class="button">
<input type="reset" value="Reset" name="reset" class="button"></td></tr>
</table>
</form>
<div class="red"  style="font-size:11px">{message}</div>
</body></html>"""

# Messages the real portal shows on login.jsp?message=<code> (codes seen in the
# owner's debug logs, 2026-11-13). notConsultAdviser wording is a stand-in.
PORTAL_MESSAGES = {
    "loginError": "Invalid Student ID or Password",
    "notActive": "Your study status is not allowed to access this system, please check with faculty officer",
    "notConsultAdviser": "You have not consulted your academic adviser. Please consult your adviser before registration",
    # Seen as the address login.jsp?message=notSupportTab (2026-11-16); the wording is a stand-in.
    "notSupportTab": "Multiple tabs or windows are not supported",
}
SCENARIO_REJECTIONS = {"not-active": "notActive", "not-adviser": "notConsultAdviser"}


class MockHandler(BaseHTTPRequestHandler):
    server_version = "UTARMock/1.0"

    def log_message(self, format_string, *args):
        if self.path.endswith((".gif", ".css", ".js", ".png", ".ico")):
            return
        print(f"[mock] {self.command} {self.path} - {format_string % args}")

    @property
    def mock_server(self):
        return self.server  # type: ignore[attr-defined]

    def _send(self, body, status=200, content_type="text/html; charset=utf-8", cookies=(), location=None):
        encoded = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(encoded)))
        if location:
            self.send_header("Location", location)
        for cookie in cookies:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()
        self.wfile.write(encoded)

    def _expired_text(self):
        """The dead-session answer (HTTP 200, a script only). Recorded 2026-12-10: pages that read send the
        browser to sessionExpiredSurvey.jsp; the add/delete/change posts and the schedule pages send it to
        sessionExpired.jsp."""
        path = urlparse(self.path).path
        target = "sessionExpired.jsp" if ("ProSurvey" in path or "/schedule/" in path) else "sessionExpiredSurvey.jsp"
        return ("\n" * 120 + f'<script language="JavaScript">window.parent.location.href="'
                f'{self.mock_server.base_path}/{target}"</script>')

    def _send_expired(self):
        self._send(self._expired_text())

    def _redirect(self, location, cookies=()):
        self._send("", status=302, location=location, cookies=cookies)

    def _session(self):
        """(id, record) of the first live session named by a JSESSIONID cookie, else (None, None)."""
        server = ensure_state(self.mock_server)
        now = time.monotonic()
        ids = [part.split("=", 1)[1].strip() for part in self.headers.get("Cookie", "").split(";")
               if part.strip().startswith("JSESSIONID=")]
        with server.state_lock:
            for sid in ids:
                record = server.sessions.get(sid)
                if not record or not record["alive"]:
                    continue
                if server.session_timeout and now - record["seen"] > server.session_timeout:
                    record["alive"] = False
                    continue
                record["seen"] = now
                return sid, record
        return None, None

    def _blocked(self):
        """True (after answering "session expired") when the page needs a logged-in session and has none."""
        server = ensure_state(self.mock_server)
        path = urlparse(self.path).path
        if not server.require_session or path.rsplit("/", 1)[-1] in OPEN_PAGES:
            return False
        _sid, record = self._session()
        if record is not None and record["user"]:
            return False
        if self.command == "POST":
            self._form()  # read the body before answering
        self._send_expired()
        return True

    def _login_success(self, user):
        """Real behaviour: the session cookie is set again after login (scoped to the app folder),
        a second login ends the first session, and the browser follows a one-time passid address."""
        server = ensure_state(self.mock_server)
        base = server.base_path
        sid, record = self._session()
        cookies = []
        with server.state_lock:
            if record is None:
                sid = secrets.token_hex(20)
                record = server.sessions[sid] = {"user": None, "alive": True, "seen": time.monotonic()}
                cookies.append(f"JSESSIONID={sid}; Path=/portal; HttpOnly")
            if server.single_session:
                previous = server.active_by_user.get(user)
                if previous and previous != sid and previous in server.sessions:
                    server.sessions[previous]["alive"] = False
            record["user"] = user
            server.active_by_user[user] = sid
            token = secrets.token_urlsafe(24)
            server.passids[token] = {"sid": sid, "visits": 0}
        cookies.append(f"JSESSIONID={sid}; Path={base}")
        self._redirect(f"{base}/indexSurvey.jsp?passid={token}", cookies)

    def _index_survey(self, token):
        """indexSurvey.jsp?passid=<token>: two redirects right after login; opened again later (for
        example pasted into a second tab) the portal refuses with login.jsp?message=notSupportTab and
        the session behind the token ends too (verified 2026-11-16)."""
        server = ensure_state(self.mock_server)
        base = server.base_path
        with server.state_lock:
            entry = server.passids.get(token)
            visits = 0
            if entry is not None:
                entry["visits"] += 1
                visits = entry["visits"]
                if visits > 2 and entry["sid"] in server.sessions:
                    server.sessions[entry["sid"]]["alive"] = False
        if entry is None:
            self._send_expired()
        elif visits == 1:
            self._redirect(f"{base}/indexSurvey.jsp?passid={token}")
        elif visits == 2:
            self._redirect(f"{base}/registration/studentRegistrationSurvey.jsp")
        else:
            self._redirect(f"{base}/login.jsp?message=notSupportTab")

    def _form(self):
        length = int(self.headers.get("Content-Length", "0"))
        self._form_lists = parse_qs(self.rfile.read(length).decode())
        return {key: values[0] for key, values in self._form_lists.items()}

    def _gate(self):
        """Count the request and apply a one-shot test failure (expire_next).
        Returns True when the request was answered here."""
        server = ensure_state(self.mock_server)
        path = urlparse(self.path).path
        with server.state_lock:
            server.hits[path.rsplit("/", 1)[-1]] += 1
            rule = next((r for suffix, r in server.expire_rules.items()
                         if path.endswith(suffix) and r["times"] > 0), None)
            if rule is not None:
                rule["times"] -= 1
        if rule is None:
            return False
        if self.command == "POST":
            self._form()
        mode = rule["mode"]
        if mode == "loginpage":
            self._send(LOGIN_PAGE.format(tmp=0, message=""))
        elif mode == "hang":
            time.sleep(server.delay)
            self._send("<div class='red'>Mock request answered too late</div>")
        else:
            if mode == "apply-then-js":
                form = {key: values[0] for key, values in self._form_lists.items()}
                self._register(form.get("reqUnit", ""), self._form_lists.get("reqMid", []))
            self._send_expired()
        return True

    def do_GET(self):
        if not self._gate() and not self._blocked():
            self._handle_get()

    def do_POST(self):
        if not self._gate() and not self._blocked():
            self._handle_post()

    def _handle_get(self):
        path = urlparse(self.path).path
        base = self.mock_server.base_path
        if path == f"{base}/login.jsp":
            code = parse_qs(urlparse(self.path).query).get("message", [""])[0]
            cookies = []
            sid, record = self._session()
            if record is None:  # the portal hands out a session cookie with the login page
                server = ensure_state(self.mock_server)
                sid = secrets.token_hex(20)
                with server.state_lock:
                    server.sessions[sid] = {"user": None, "alive": True, "seen": time.monotonic()}
                cookies.append(f"JSESSIONID={sid}; Path=/portal; HttpOnly")
            self._send(LOGIN_PAGE.format(tmp=int(time.time() * 1000), message=PORTAL_MESSAGES.get(code, "")),
                       cookies=cookies)
        elif path == f"{base}/indexSurvey.jsp":
            self._index_survey(parse_qs(urlparse(self.path).query).get("passid", [""])[0])
        elif path in (f"{base}/sessionExpiredSurvey.jsp", f"{base}/sessionExpired.jsp"):
            self._send("<html><body>Your session has expired. Please log in again.</body></html>")
        elif path in (f"{base}/logoutSurvey.jsp", f"{base}/logoutBeforeSurvey.jsp"):
            self._logout()
        elif path in (f"{base}/schedule/masterSchedule.jsp", f"{base}/schedule/masterScheduleSurvey.jsp"):
            query = {key: values[0] for key, values in parse_qs(urlparse(self.path).query).items()}
            self._send(self._schedule_page(query.get("reqUnit", ""), query.get("reqCPage", "1")))
        elif path == f"{base}/registration/viewStuTimetablePopSurvey.jsp":
            self._send(self._timetable_popup())
        elif path == f"{base}/registration/viewStaticStructure.jsp":
            self._send("<html><body><h3>Programme structure</h3><p>Mock programme structure.</p></body></html>")
        elif path.endswith("/Kaptcha.jpg"):
            with open(CAPTCHA_IMAGE, "rb") as image:
                self._send(image.read(), content_type="image/jpeg")
        elif path == f"{base}/registration/studentRegistrationSurvey.jsp":
            if self.mock_server.scenario == "closed":
                # Registration closed: login is accepted, then every page answers
                # "session expired" (what the real portal does outside the window).
                self._send_expired()
            else:
                server = ensure_state(self.mock_server)
                if server.two_step_register:
                    self._send(self._home_page(base, register=server.registration_open, button_link=True))
                else:
                    self._send(self._home_page(base, unit_lookup=server.registration_open))
        elif path == f"{base}/registration/registerUnitSurvey.jsp":  # the page the Register button opens
            if not ensure_state(self.mock_server).registration_open:
                self._redirect(f"{base}/registration/studentRegistrationSurvey.jsp")
                return
            self._send(self._home_page(base, unit_lookup=ensure_state(self.mock_server).registration_open))
        elif path == f"{base}/registration/registerCourse.jsp":
            self._send(self._home_page(base, register=True))
        elif path.endswith("/js/myPublicFunction.js"):  # the one script the pages call that the mock must provide
            self._send(PUBLIC_FUNCTION_JS, content_type="application/javascript")
        elif path.endswith((".gif", ".css", ".js", ".png", ".ico")):  # the real pages' static files: not mocked
            self._send("", content_type="application/octet-stream")
        else:
            self._send("Not found", status=404)

    def _handle_post(self):
        path = urlparse(self.path).path
        base = self.mock_server.base_path
        form = self._form()
        if path == f"{base}/loginProSurvey.jsp":
            if self.mock_server.scenario == "session-expired":
                self._send_expired()
            elif self.mock_server.scenario in SCENARIO_REJECTIONS:
                # Real portal: the account is refused and the browser is sent
                # back to the login page with a reason code.
                code = SCENARIO_REJECTIONS[self.mock_server.scenario]
                self._send(f"<script>location.href='{base}/login.jsp?message={code}'</script>")
            elif form.get("reqFregkey") == "invalid":
                self._send("<div>Invalid Student ID or Password</div>")
            else:
                self._login_success(form.get("reqFregkey", ""))
        elif path == f"{base}/registration/registerUnitSurvey.jsp":
            if not ensure_state(self.mock_server).registration_open:
                self._redirect(f"{base}/registration/studentRegistrationSurvey.jsp")  # closed, as on the real portal
            else:
                self._send(self._unit_page(form.get("reqUnit", "MOCK1001")))
        elif path == f"{base}/registration/registerUnitProSurvey.jsp":
            if self.mock_server.scenario == "timeout":
                # The request hangs and is lost: nothing is registered, so runs
                # stay deterministic however long the client waits.
                time.sleep(self.mock_server.delay)
                self._send("<div class='red'>Mock request timed out</div>")
            elif not ensure_state(self.mock_server).registration_open:
                # Closed (recorded 2026-12-11): an add goes back to the landing page with no message; a delete is
                # answered "drop-success" although nothing is dropped. Nothing changes either way.
                suffix = "?message=drop-success" if form.get("act") == "drop" else ""
                self._redirect(f"{base}/registration/studentRegistrationSurvey.jsp{suffix}")
            elif form.get("act") == "drop":
                self._drop(self._form_lists.get("reqRegId", []))
            elif self.mock_server.scenario == "register-fail":
                self._send(mock_pages.inject(self._unit_page(form.get("reqUnit", "")),
                                         mock_pages.alert_script("Please select a valid class combination")))
            else:
                self._add(form.get("reqUnit", ""), self._form_lists.get("reqMid", []))
        elif path in (f"{base}/schedule/masterScheduleSurvey.jsp", f"{base}/schedule/masterSchedule.jsp"):
            self._send(self._schedule_page(form.get("reqUnit", ""), form.get("reqCPage", "1")))
        elif path == f"{base}/registration/changeClassSurvey.jsp":
            key = key_of(ensure_state(self.mock_server), CHANGE_ID, int(form.get("reqRGSid", "0") or 0))
            self._send(self._change_page(key) if key else self._expired_text())
        elif path == f"{base}/registration/changeClassProSurvey.jsp":
            self._change(form.get("reqRGSid", ""), form.get("reqNewMid", ""))
        else:
            self._send("Not found", status=404)

    def _logout(self):
        """logoutSurvey.jsp (the 360 s page timer and the Log Out tab): ends the session, 302 to login.jsp."""
        server = ensure_state(self.mock_server)
        _sid, record = self._session()
        if record is not None:
            with server.state_lock:
                record["alive"] = False
        self._redirect("login.jsp")

    def _schedule_page(self, unit, page):
        """Master schedule (course timetable preview): classes without seats. A unit code lists that unit; with
        no code page 1 lists the registered units and later pages are empty ("No record found!!!")."""
        server = ensure_state(self.mock_server)
        units = [unit] if unit else (list(server.registered) if page in ("1", "") else [])
        units = [code for code in units if code not in server.unknown_units]
        rows, number = [], 0
        for code in units:
            rows.append(f"<tr><td class='normalTbl-sub3header' colspan='11' height='15px'>"
                        f"{code} - MOCK COURSE {code} [3.00]</td></tr>")
            for slot_type in SLOT_TYPES:
                for group in (1, 2, 3):
                    number += 1
                    day, start, hours = slot_time(server, code, slot_type, group)
                    rows.append(
                        f'<tr align="center"><td >{number}</td><td >{slot_type}</td><td >{group}</td>'
                        f'<td >Physical</td><td align="center" >30</td><td>{day}</td>'
                        f'<td>{format_time(start, hours)}</td><td>{float(hours)}</td><td>1-14</td>'
                        f'<td>M{100 + number}</td><td ></td></tr>')
        if not rows:
            rows = ['<tr align="center"><td colspan="10" class="red">No record found!!!</td></tr>']
        return mock_pages.fill("schedule", server.base_path, PAGE=page or "1", UNIT=unit,
                               SCHEDULE_ROWS="\n".join(rows))

    def _timetable_popup(self):
        """Popup of the student's own timetable (viewStuTimetablePopSurvey.jsp): the registered classes."""
        server = ensure_state(self.mock_server)
        rows = "".join(
            f"<tr><td>{code}</td><td>{slot_type}{group}</td><td>{' '.join(map(str, slot_time(server, code, slot_type, group)[:1]))}"
            f" {format_time(*slot_time(server, code, slot_type, group)[1:])}</td></tr>"
            for code, entry in list(server.registered.items()) for slot_type, group in entry["classes"].items())
        return f"<html><body><h3>My Timetable</h3><table>{rows}</table></body></html>"

    def _add(self, unit_code, mids):
        """Add answer as on the real portal: 302 to ?message=insert-success, or HTTP 200 with an alert."""
        base = self.mock_server.base_path
        error = self._register(unit_code, mids)
        if error is None:
            self._redirect(f"{base}/registration/studentRegistrationSurvey.jsp?message=insert-success")
        else:
            self._send(mock_pages.inject(self._unit_page(unit_code), error))

    def _drop(self, reg_ids):
        """Delete the selected registered courses: 302 to ?message=drop-success."""
        server = ensure_state(self.mock_server)
        codes = [key_of(server, REG_ID, int(reg_id)) for reg_id in reg_ids if reg_id.isdigit()]
        with server.state_lock:
            for code in codes:
                server.registered.pop(code, None)
        self._redirect(f"{server.base_path}/registration/studentRegistrationSurvey.jsp?message=drop-success")

    def _change(self, change_id, new_mid):
        """Switch one class to another group: HTTP 200 "Updated Successfully", or an alert when refused."""
        server = ensure_state(self.mock_server)
        key = key_of(server, CHANGE_ID, int(change_id)) if change_id.isdigit() else None
        target = key_of(server, MID, int(new_mid)) if new_mid.isdigit() else None
        if not key or not target or target[:2] != key:
            self._send(self._change_page(key, alert="Please select a class") if key else self._expired_text())
            return
        code, slot_type = key
        with server.state_lock:
            entry = server.registered.get(code)
            if entry is None:
                self._send_expired()
                return
            if target in server.full_slots:
                error = "Insert failed, the selected class is full"
            else:
                error = self._clash(code, {slot_type: target[2]}, skip=code)
            if error is None:
                entry["classes"][slot_type] = target[2]
        if error:
            self._send(self._change_page(key, alert=error))
        else:
            self._send(self._change_page(key, message="Updated Successfully"))

    def _clash(self, unit_code, classes, skip):
        """CLASH_MESSAGE when the classes overlap another registered course (state_lock held), else None."""
        server = ensure_state(self.mock_server)
        for other_code, other in server.registered.items():
            if other_code == skip:
                continue
            for slot_type, group in classes.items():
                day, start, hours = slot_time(server, unit_code, slot_type, group)
                for other_type, other_group in other["classes"].items():
                    o_day, o_start, o_hours = slot_time(server, other_code, other_type, other_group)
                    if day == o_day and start < o_start + o_hours and o_start < start + hours:
                        return CLASH_MESSAGE
        return None

    def _register(self, unit_code, mids):
        """Apply a registration like the real portal: reject full or clashing
        classes, otherwise record it so the registered-courses page shows it."""
        server = ensure_state(self.mock_server)
        with server.state_lock:
            server.processed_submits += 1
        classes = {}
        for mid in mids:
            key = key_of(server, MID, int(mid)) if mid.isdigit() else None
            if key and key[0] == unit_code:
                classes[key[1]] = key[2]
        if not unit_code or not classes:
            return "<script>alert('Insert failed, no class selected');</script>"
        with server.state_lock:
            for slot_type, group in classes.items():
                if (unit_code, slot_type, group) in server.full_slots:
                    return "<script>alert('Insert failed, the selected class is full');</script>"
            error = self._clash(unit_code, classes, skip=unit_code)
            if error:
                return f"<script>alert('{error}');</script>"
            server.registered[unit_code] = {
                "name": f"MOCK COURSE {unit_code}",
                "credit": server.credits.get(unit_code, 3.0),
                "classes": classes,
            }
        return None

    def _registered_blocks(self):
        """Registered courses in the real page's layout (numeric ids as on the portal)."""
        server = ensure_state(self.mock_server)
        blocks, number = [], 0
        for code, entry in list(server.registered.items()):
            rows = []
            for slot_type in SLOT_TYPES:
                if slot_type not in entry["classes"]:
                    continue
                group = entry["classes"][slot_type]
                day, start, hours = slot_time(server, code, slot_type, group)
                number += 1
                rows.append((number, slot_type, group, 100, day, format_time(start, hours), float(hours),
                             f"M{100 + number}", ident(server, (code, slot_type), CHANGE_ID)))
            blocks.append(mock_pages.course_block(code, f'{entry["name"]} [MOCK]', entry["credit"],
                                                  ident(server, code, REG_ID), rows))
        return "\n".join(blocks)

    def _home_page(self, base, register=False, unit_lookup=False, button_link=False, message=""):
        server = ensure_state(self.mock_server)
        # Unit lookup form of the old one-step page; the real one-step page does not exist any more.
        fee_check = (
            " onsubmit=\"if (!confirm('This course has an additional fee of RM100. Proceed to register?')) return false;\""
            if server.fee_confirm else ""
        )
        lookup_form = (
            f'<form name="frmUnit" action="{base}/registration/registerUnitSurvey.jsp" method="post"{fee_check}>'
            '<input type="text" id="reqUnit" name="reqUnit" value=""></form>'
            if unit_lookup else ""
        )
        total = sum(entry["credit"] for entry in list(server.registered.values()))
        total_text = str(int(total)) if float(total).is_integer() else str(total)
        if not server.registration_open:
            return self._closed_page(base, total_text)
        page = mock_pages.fill(
            "landing", base,
            TBLGRID=mock_pages.tbl_grid(server.max_credit, total_text, register, lookup_form),
            REGISTERED_BLOCKS=self._registered_blocks(),
            CONFIRM_DELETE_ROW=mock_pages.CONFIRM_DELETE_ROW if server.registered else "",
        )
        if message:  # what the browser shows after a redirect such as ?message=drop-success: nothing extra
            page = mock_pages.inject(page, f"<!-- {message} -->")
        return page

    def _closed_page(self, base, total_text):
        """Landing page while registration is closed (recorded 2026-12-11): a notice with the open window, the
        student table (credit shown) and no Register button, no registered list and no registration form."""
        server = ensure_state(self.mock_server)
        page = mock_pages.fill("landing", base, REGISTERED_BLOCKS="", CONFIRM_DELETE_ROW="",
                               TBLGRID=mock_pages.CLOSED_NOTICE + mock_pages.tbl_grid(server.max_credit, total_text, False, ""))
        start = page.index('<form name="frmSummary"')
        return page[:start] + page[page.index("</form>", start) + len("</form>"):]

    def _lookup_page(self, unit_code, rows_html="", needs="", name="", alert=None, error=""):
        server = ensure_state(self.mock_server)
        base = server.base_path
        form = mock_pages.summary_form(unit_code, "", ("No", "Type", "Group", "Mode", "Class Size", "Week", "Day",
                                                       "Time", "Hour", "Room", "Reg.", "Avail", "Remark", ""),
                                       rows_html) if unit_code else ""
        page = mock_pages.fill("register", base, UNIT=unit_code, UNIT_NAME=name or error, COURSE_NEEDS=needs,
                               SUMMARY_FORM=form, ALERT_SCRIPT=mock_pages.alert_script(alert) if alert else "")
        if server.fee_confirm:  # the lookup form asks about an additional fee, like the real portal does
            page = page.replace('onSubmit="return validate()"', 'onSubmit="if (!validate()) return false; if (!confirm('
                                "'This course has an additional fee of RM100. Proceed to register?')) return false;\"", 1)
        return page

    def _unit_page(self, unit_code):
        """Lookup answer: class rows with the real columns (No, Type, Group, Mode, Class Size, Week, Day,
        Time, Hour, Room, Reg., Avail, Remark, checkbox) or the real "No Record Found" answer."""
        server = ensure_state(self.mock_server)
        if unit_code in server.unknown_units:
            rows = ('<tr align="center"><td colspan="14"><div class="red">No Record Found!!!</div></td></tr>')
            return self._lookup_page(unit_code, rows, name=f"MOCK COURSE {unit_code}",
                                     alert="Course is not found in your programme structure")
        rows, number = [f'<tr valign="middle"><td class="normalTbl-sub3header" colspan="14" height="15px">'
                        f'{unit_code} - MOCK COURSE {unit_code}</td></tr>'], 0
        for slot_type in SLOT_TYPES:
            for group in (1, 2, 3):
                number += 1
                day, start, hours = slot_time(server, unit_code, slot_type, group)
                full = (unit_code, slot_type, group) in server.full_slots
                mid = ident(server, (unit_code, slot_type, group), MID)
                checkbox = "" if full else f'<input type="checkbox" name="reqMid" value="{mid}" >'
                rows.append(
                    f"<tr align=\"center\" onMouseOver=\"onSelectLine(this,'subRow_{mid}','#f7f7e7')\" "
                    f"onMouseOut=\"onSelectLine(this,'subRow_{mid}','#FFFFFF')\">"
                    f'<td >{number}</td><td >{slot_type}</td><td >{group}</td><td >Physical</td><td >30</td>'
                    f'<td >1-14</td><td>{day}</td><td>{format_time(start, hours)}</td><td>{float(hours)}</td>'
                    f'<td>M{100 + number}</td><td align="center"><b>{30 if full else 10}</b></td>'
                    f'<td align="center"><b>{0 if full else 20}</b></td><td align="center"></td>'
                    f'<td align="center">{checkbox}</td></tr>'
                )
        return self._lookup_page(unit_code, "\n".join(rows), name=f"MOCK COURSE {unit_code}",
                                 needs='<BR><div align="center"><h2><font class="red">*</font> '
                                       'This course needs  1 Lecture,  1 Tutorial</h2></div>')

    def _change_page(self, reg_key, message="", alert=None):
        """Change Class page for one registered class: current group, and the other groups with a radio."""
        server = ensure_state(self.mock_server)
        code, slot_type = reg_key
        current = server.registered.get(code, {}).get("classes", {}).get(slot_type)
        head = "".join(f'<td class="normalTbl-subheader">{cell}</td>' for cell in
                       ("No", "Type", "Section", "Mode", "Class Size", "Day", "Time", "Hour", "Week", "Room",
                        "Reg.", "Avail", ""))

        def cells(number, group, radio):
            day, start, hours = slot_time(server, code, slot_type, group)
            full = (code, slot_type, group) in server.full_slots
            box = "" if radio is None or full else (
                f'<input type="radio" name="reqNewMid" value="{ident(server, (code, slot_type, group), MID)}" class="iform" >')
            return (f'<tr align="center"><td >{number}</td><td >{slot_type}</td><td >{group}</td><td >Physical</td>'
                    f'<td >30</td><td>{day}</td><td>{format_time(start, hours)}</td><td>{float(hours)}</td>'
                    f'<td>1-14</td><td>M{100 + group}</td><td align="center"><b>{30 if full else 10}</b></td>'
                    f'<td align="center"><b>{0 if full else 20}</b></td><td align="center">{box}</td></tr>')

        others = [group for group in (1, 2, 3) if group != current]
        body = (f'<tr valign="middle"><td class="normalTbl-sub3header" colspan="13">{code} - MOCK COURSE {code}</td></tr>'
                '<tr valign="middle"><td class="normalTbl-sub2header" colspan="13">Current Class</td></tr>'
                + (cells(1, current, None) if current else "")
                + '<tr valign="middle"><td class="normalTbl-sub2header" colspan="13">Other Classes</td></tr>'
                + "".join(cells(index, group, True) for index, group in enumerate(others, 1)))
        form = (f'<form name="frmSummary" action="changeClassProSurvey.jsp" method="post">'
                f'<input type="hidden" id="reqRGSid" name="reqRGSid" value="{ident(server, reg_key, CHANGE_ID)}">'
                '<input type="hidden" name="act" value="update"><div id="overviewSector">'
                f'<table width="90%" border="0" align="center" cellpadding="0" cellspacing="0" class="normal">'
                f'<tr align="center">{head}</tr>{body}<tr align="center"><td colspan="13"><BR>'
                '<input type="button" name="Submit" value="Change" class="button" onClick="onSubmitClick()">'
                '</td></tr></table></div></form>')
        done = f'<div align="center" class="red">{message}</div>' if message else ""
        return mock_pages.fill("change", server.base_path, CHANGE_FORM=form, DONE_MESSAGE=done) + (
            mock_pages.alert_script(alert) if alert else "")



def create_server(host="127.0.0.1", port=0, scenario="success", delay=15):
    """Build a configured mock server without starting it."""
    server = ThreadingHTTPServer((host, port), MockHandler)
    server.daemon_threads = True
    server.base_path = "/portal/courseRegStu"
    server.scenario = scenario
    server.delay = delay
    ensure_state(server).registration_open = scenario != "registration-closed"
    return server


def run_server(host, port, scenario, delay):
    server = create_server(host, port, scenario, delay)
    print(f"Mock UTAR server: http://{host}:{port}{server.base_path}")
    print(f"Scenario: {scenario}. Set UTAR_BASE_URL to the URL above.")
    server.serve_forever()


def main():
    parser = argparse.ArgumentParser(description="Run a local UTAR mock server")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument(
        "--scenario",
        choices=("success", "register-fail", "timeout", "session-expired", "closed", "not-active", "not-adviser",
                 "registration-closed"),
        default="success",
    )
    parser.add_argument("--delay", type=float, default=15, help="Timeout scenario delay in seconds")
    args = parser.parse_args()
    run_server(args.host, args.port, args.scenario, args.delay)


if __name__ == "__main__":
    main()
