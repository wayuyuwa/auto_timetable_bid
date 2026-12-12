"""Playwright implementation for UTAR course registration."""

import functools
import json
import queue
import re
import threading
import time
from concurrent.futures import Future
from concurrent.futures import TimeoutError as FutureTimeoutError
from threading import Event

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import sync_playwright

from ..models.course import Course
from ..utils.captcha_solver import CaptchaSolver
from ..utils.config import (
    COURSE_REGISTRATION_URL,
    LOGIN_URL,
    PLAYWRIGHT_ARGS,
    WAIT_TIME_LONG,
    WAIT_TIME_SHORT,
)
from ..utils.browser_setup import missing_browser_message
from ..utils.diagnostics import on_mock, save_page
from ..utils.logger import setup_logger
from .errors import (
    BrowserMissing,
    InvalidCredentials,
    LoginError,
    PortalClosed,
    PortalUnavailable,
    portal_rejection,
)
from .html_parser import parse_home_page, parse_registered_courses, parse_unit_slots, registration_form_open

logger = setup_logger(__name__)

# How long cleanup() waits for an in-flight browser operation before giving up.
CLEANUP_WAIT_SECONDS = 15

_KEPT = []  # scrapers whose browser was left open after a run (keep browser open)
_KEPT_LOCK = threading.Lock()


def close_kept_browser():
    """Close every browser that was left open after a run."""
    with _KEPT_LOCK:
        kept = list(_KEPT)
        _KEPT.clear()
    for scraper in kept:
        try:
            scraper.cleanup()
        except Exception as error:  # noqa: BLE001
            logger.warning("Could not close the kept browser: %s", error)


# Runs in every page of the browser. When a page on https is about to send a form to http on the SAME host (default or same port),
# the form is sent to https instead (so nothing leaves unencrypted and Chrome shows no warning).
UPGRADE_FORM_SCRIPT = """
(() => {
  if (location.protocol !== 'https:') return;
  const upgrade = (form) => {
    try {
      const target = new URL(form.getAttribute('action') || '', location.href);
      const samePlace = target.hostname === location.hostname && (target.port === '' || target.port === location.port);
      if (target.protocol === 'http:' && samePlace) {
        target.protocol = 'https:';
        form.setAttribute('action', target.href);
      }
    } catch (error) { /* leave the form as it is */ }
  };
  document.addEventListener('submit', (event) => upgrade(event.target), true);
  const submit = HTMLFormElement.prototype.submit;
  HTMLFormElement.prototype.submit = function () { upgrade(this); return submit.call(this); };
})();
"""


def dismiss_insecure_form(page) -> bool:
    """Last resort when the form could not be upgraded to https: click "Send anyway" when Chrome stops
    a form that goes from https to http.

    Chrome shows "The information you're about to submit is not secure" (title "Form is not secure")
    in a visible browser when the portal's login moves on to an http address. A person would click
    "Send anyway"; this does the same, and only for that exact page (never for a certificate error).
    Returns True when it clicked."""
    try:
        if not page.url.startswith("chrome-error://") or page.title() != "Form is not secure":
            return False
        button = page.locator("#proceed-button")
        if not button.count():
            return False
        logger.warning("Chrome stopped an https-to-http form; clicking 'Send anyway'")
        button.click(timeout=3000)
        return True
    except PlaywrightError:
        return False  # the page moved on while looking


class SessionExpired(RuntimeError):
    """The portal ended the session (it answers with its sessionExpired page).
    The message keeps the word "expired": PlanRunner looks for it."""


class _OwnerThread:
    """Single daemon thread that owns the Playwright sync API objects.

    Playwright's sync API must be used from the thread that started it, but
    login/bid run on worker threads and cleanup runs on the UI thread, so every
    browser call is funnelled through this one thread.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._queue = None
        self._thread = None

    def _ensure_started(self):
        with self._lock:
            if self._thread is None:
                self._queue = queue.Queue()
                self._thread = threading.Thread(
                    target=self._run, args=(self._queue,), name="playwright-owner", daemon=True
                )
                self._thread.start()
            return self._queue

    @staticmethod
    def _run(work_queue):
        while True:
            func, future = work_queue.get()
            if func is None:
                return
            if not future.set_running_or_notify_cancel():
                continue
            try:
                future.set_result(func())
            except BaseException as error:
                future.set_exception(error)

    def call(self, func, timeout=None):
        if threading.current_thread() is self._thread:
            return func()
        future = Future()
        self._ensure_started().put((func, future))
        return future.result(timeout)

    def stop(self):
        """Let the thread exit after queued work; a later call() starts a new one."""
        with self._lock:
            if self._thread is None:
                return
            self._queue.put((None, None))
            self._queue = None
            self._thread = None


def _on_owner_thread(method):
    """Run a PlaywrightScraper method on its owner thread."""

    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        return self._owner.call(lambda: method(self, *args, **kwargs))

    return wrapper


class PlaywrightScraper:
    """Browser scraper with explicit ownership of Playwright resources."""

    def __init__(self):
        self._playwright = None
        self.browser = None
        self.context = None
        self.page = None
        self.captcha_solver = CaptchaSolver()
        self.student_id = None
        self.password = None
        self._headless_mode = False
        self._is_cleaning_up = False
        self._cancellation_token = Event()
        self._is_logged_in = False
        self._owner = _OwnerThread()
        self.on_login_progress = None  # optional callback(attempt, max, previous_reason)

    def set_headless_mode(self, enabled: bool):
        self._headless_mode = enabled

    def reset_cancellation(self):
        self._cancellation_token.clear()

    def cancel(self):
        self._cancellation_token.set()
        logger.info("Playwright cancellation requested")

    def _check_cancellation(self):
        if self._cancellation_token.is_set():
            raise RuntimeError("Operation cancelled by user")
        if self._is_cleaning_up:
            raise RuntimeError("Playwright scraper is being cleaned up")

    def is_cancelled(self) -> bool:
        return self._cancellation_token.is_set()

    def browser_closed(self) -> bool:
        """True when the browser window was closed (or crashed) while this scraper still needs it.
        Reads local flags only, so it is safe to call while the owner thread is busy."""
        if self._is_cleaning_up or self.page is None or self.browser is None:
            return False
        try:
            return (not self.browser.is_connected()) or self.page.is_closed()
        except Exception:  # noqa: BLE001
            return False

    def is_logged_in(self) -> bool:
        return self._is_logged_in

    def _ensure_page(self):
        if self.page:
            return self.page
        if self._is_cleaning_up:
            raise RuntimeError("Playwright scraper is being cleaned up")

        self._playwright = sync_playwright().start()
        args = [option for option in PLAYWRIGHT_ARGS if option]
        try:
            self.browser = self._playwright.chromium.launch(
                headless=self._headless_mode,
                args=args,
            )
        except PlaywrightError as error:
            # Do not leave the Playwright driver process running.
            try:
                self._playwright.stop()
            except Exception:  # noqa: BLE001
                pass
            self._playwright = None
            if "Executable doesn't exist" in str(error) or "playwright install" in str(error):
                raise BrowserMissing(missing_browser_message()) from error
            raise
        self.context = self.browser.new_context()
        self.context.add_init_script(UPGRADE_FORM_SCRIPT)
        self.page = self.context.new_page()
        self.page.set_default_timeout(WAIT_TIME_LONG * 1000)
        return self.page

    def _goto(self, url: str, page=None):
        self._check_cancellation()
        page = page or self._ensure_page()
        page.goto(url, wait_until="domcontentloaded")
        if on_mock():
            # Against the mock portal, keep a picture + HTML of every page visited.
            save_page(page, "page-" + url.rstrip("/").rsplit("/", 1)[-1].split("?")[0])
        self._check_cancellation()

    @classmethod
    def _session_gone(cls, page, deep=True) -> bool:
        """The portal's expired page, or its plain login form (no "Log Out" link), is showing.
        Only for registration pages: during login a login form can just mean a wrong captcha.

        deep=False looks at the address only. Use it after a timeout: reading the page then can
        wait for a request the portal never answers (a bid that timed out took 30 s to give up
        instead of 3 s, and Stop was held up with it)."""
        try:
            if "sessionExpired" in page.url:
                return True
        except PlaywrightError:
            return False
        if not deep:
            return False
        if cls._looks_expired(page):
            return True
        try:
            return bool(page.locator("input[name=kaptchafield]").count()) and not page.locator(
                "span:has-text('Log Out')").count()
        except PlaywrightError:
            return False

    def _open(self, url: str, page=None):
        """Go to a portal page (in `page`, default the main tab); SessionExpired when the session has ended."""
        page = page or self._ensure_page()
        self._goto(url, page)
        if self._session_gone(page):
            self._is_logged_in = False
            raise SessionExpired("Session expired")

    def _expired_after(self, error) -> bool:
        """True when `error` came from an ended session: SessionExpired itself, or a
        timeout while waiting for a page element after the portal sent the expired page."""
        if isinstance(error, SessionExpired):
            return True
        return (isinstance(error, PlaywrightTimeoutError) and bool(self.page)
                and self._session_gone(self.page, deep=False))

    def _relogin(self):
        """Log in again after the portal ended the session (stale cookies cleared first)."""
        if not self.student_id or not self.password:
            raise SessionExpired("Session expired and there are no stored credentials to log in again")
        logger.warning("Session expired; logging in again")
        self._is_logged_in = False
        try:
            if self.context:
                self.context.clear_cookies()
            self.login(self.student_id, self.password, max_retries=2, progress=lambda *_: None)
        except LoginError as error:
            raise SessionExpired(f"Session expired and logging in again failed: {error}") from error

    def _with_relogin(self, operation):
        """Run a read-only page operation. If the portal ended the session, log in
        again once and run it again (reading never bids, so repeating it is safe)."""
        try:
            return operation()
        except (SessionExpired, PlaywrightTimeoutError) as error:
            if not self._expired_after(error):
                raise
        self._relogin()
        return operation()

    LOGIN_ATTEMPTS = 3
    CLOSED_AFTER = 2

    @_on_owner_thread
    def login(self, student_id: str, password: str, max_retries: int = None, progress=None) -> bool:
        """Log in through the real login form. Retries wrong captchas and
        timeouts; raises InvalidCredentials / PortalClosed / PortalUnavailable."""
        if not student_id or not password:
            raise InvalidCredentials("Student ID and password are required.")

        self.student_id = student_id
        self.password = password
        self._is_logged_in = False
        attempts = max_retries or self.LOGIN_ATTEMPTS
        progress = progress or self.on_login_progress
        page = self._ensure_page()
        reasons, closed_streak = [], 0
        for attempt in range(1, attempts + 1):
            self._check_cancellation()
            if progress:
                try:
                    progress(attempt, attempts, reasons[-1] if reasons else None)
                except Exception:  # noqa: BLE001
                    pass
            reason, closed = self._login_once(page, student_id, password)
            if reason is None:
                self._is_logged_in = True
                return True
            reasons.append(reason)
            logger.warning("Playwright login attempt %s/%s failed: %s", attempt, attempts, reason)
            save_page(page, f"login-attempt-{attempt}")
            closed_streak = closed_streak + 1 if closed else 0
            if closed_streak >= self.CLOSED_AFTER:
                break
            if attempt < attempts and reason != "Wrong captcha":
                if self._cancellation_token.wait(min(1.0 * attempt, 3.0)):
                    self._check_cancellation()
        self._check_cancellation()
        summary = "; ".join(f"{index}: {text}" for index, text in enumerate(reasons, 1))
        if closed_streak >= self.CLOSED_AFTER or (reasons and all("session expired" in r for r in reasons)):
            raise PortalClosed(
                f"Login failed after {len(reasons)} attempt(s). The portal accepted the login but "
                "then answered 'session expired'; course registration may be closed right now. "
                f"({summary})", reasons)
        raise PortalUnavailable(f"Login failed after {len(reasons)} attempt(s). ({summary})", reasons)

    def _wait_login_outcome(self, page) -> str:
        """After submitting the login form, wait until the portal decides:
        "ok" (Log Out shown), "invalid", "expired", "message:<code>" (sent back
        to login.jsp?message=<code>) or "timeout"."""
        deadline = time.time() + WAIT_TIME_LONG
        while True:
            self._check_cancellation()
            if dismiss_insecure_form(page):
                deadline = time.time() + WAIT_TIME_LONG  # the answer comes after the click: wait for it
                continue
            url = page.url
            match = re.search(r"login\.jsp\?message=([A-Za-z]+)", url)
            if match:
                try:
                    page.wait_for_load_state("domcontentloaded", timeout=WAIT_TIME_LONG * 1000)
                except PlaywrightTimeoutError:
                    pass
                return f"message:{match.group(1)}"
            if "sessionExpired" in url:
                return "expired"
            try:
                if page.locator("span:has-text('Log Out')").count():
                    return "ok"
                if page.locator(":text('Invalid')").count():
                    return "invalid"
            except PlaywrightError:
                pass  # page is navigating
            if time.time() >= deadline:
                return "expired" if self._looks_expired(page) else "timeout"
            page.wait_for_timeout(150)

    @staticmethod
    def _red_text(page) -> str:
        try:
            texts = [" ".join(t.split()) for t in page.locator(".red").all_inner_texts()]
        except PlaywrightError:
            return ""
        return next((text for text in texts if text), "")

    @staticmethod
    def _looks_expired(page) -> bool:
        # The expired answer is a script that moves the browser on, so the page can be
        # mid-navigation (content() fails then): look again before saying "no".
        for attempt in range(3):
            try:
                return "sessionExpired" in page.url or "sessionExpired" in page.content()
            except PlaywrightError:
                if attempt == 2:
                    return False
                try:
                    page.wait_for_timeout(200)
                except PlaywrightError:
                    return False
        return False

    def _login_once(self, page, student_id, password):
        """(None, False) on success, else (reason, looks_closed)."""
        try:
            self._goto(LOGIN_URL)
            page.locator("form[name=frmParam]").wait_for(state="visible", timeout=WAIT_TIME_LONG * 1000)
            page.locator("input[name=reqFregkey]").fill(student_id)
            page.locator("input[name=reqPassword]").fill(password)
            captcha = page.locator("input[name=kaptchafield]").locator("xpath=preceding-sibling::img[1]")
            captcha_bytes = captcha.screenshot()
            page.locator("input[name=kaptchafield]").fill(self.captcha_solver.solve(captcha_bytes))
            self._check_cancellation()
            page.locator("input[name=kaptchafield]").press("Enter")
            outcome = self._wait_login_outcome(page)
            self._check_cancellation()
            if outcome == "expired":
                return "Portal answered session expired at login", True
            if outcome.startswith("message:"):
                code = outcome.split(":", 1)[1]
                text = self._red_text(page)
                save_page(page, f"login-message-{code}")
                rejection = portal_rejection(code, text)
                if rejection is not None:
                    raise rejection
                return f"Portal sent the login back ({code}): {text or 'no message'}", False
            if outcome == "timeout":
                save_page(page, "login-no-answer")
                return f"The portal did not answer within {WAIT_TIME_LONG:g}s", False
            body = page.content()
            if "Invalid code" in body:
                return "Wrong captcha", False
            if "Invalid" in body and "Log Out" not in body:
                raise InvalidCredentials("Login failed: the portal rejected the student ID or password. "
                                         "Please check your credentials.")
            # Logged in. Outside the registration window the next page answers
            # "session expired"; find that out now instead of during bidding.
            self._goto(COURSE_REGISTRATION_URL)
            if self._looks_expired(page):
                return "Login accepted, then the portal answered session expired", True
            return None, False
        except (LoginError, BrowserMissing):
            raise
        except PlaywrightTimeoutError:
            self._check_cancellation()
            return f"The portal did not answer within {WAIT_TIME_LONG:g}s", False
        except PlaywrightError as error:
            self._check_cancellation()
            return f"Browser error: {str(error).splitlines()[0]}", False

    @_on_owner_thread
    def get_home_page_data(self):
        def read():
            self._open(COURSE_REGISTRATION_URL)
            return parse_home_page(self.page.content()), self.context.cookies()

        return self._with_relogin(read)

    @_on_owner_thread
    def get_registered_courses(self) -> dict:
        """Read the registered-courses page: the source of truth for what is
        actually registered. Returns {"courses": [...], "info": {...}}."""

        def read():
            self._open(COURSE_REGISTRATION_URL)
            html = self.page.content()
            save_page(self.page, "registered-page")
            return {"courses": parse_registered_courses(html), "info": parse_home_page(html)}

        return self._with_relogin(read)

    @_on_owner_thread
    def registration_open(self, unit_code=None) -> bool:
        """True when the portal takes bids: its registration form (unit lookup box) is on the
        registration page. Reads only, never bids. unit_code is accepted for the same call as the
        BeautifulSoup scraper and not needed here."""

        def read():
            self._open(COURSE_REGISTRATION_URL)
            return registration_form_open(self.page.content())

        return self._with_relogin(read)

    @_on_owner_thread
    def get_unit_slots(self, unit_code: str) -> list:
        """Class slots offered for a unit (timing, availability, selectable)."""

        def read():
            page = self._ensure_page()
            self._search_unit(page, unit_code)
            return parse_unit_slots(page.content())

        return self._with_relogin(read)

    @_on_owner_thread
    def store_cookies(self, path: str = "cookies.txt"):
        if self.context:
            with open(path, "w", encoding="utf-8") as file:
                json.dump(self.context.cookies(), file)

    def _registered_codes(self) -> set:
        """Course codes on the registered-courses page."""
        self._open(COURSE_REGISTRATION_URL)
        return {entry["code"] for entry in parse_registered_courses(self.page.content())}

    @_on_owner_thread
    def register_course(self, course: Course) -> tuple[str, bool]:
        """Bid one course. If the session ends, log in again; a bid that may have
        reached the portal is never sent again before the registered list was read."""
        clicked = []  # filled once Submit was clicked

        try:
            return self._register_once(course, clicked)
        except (SessionExpired, PlaywrightTimeoutError) as error:
            if not self._expired_after(error):
                raise
        self._relogin()
        if clicked and course.code in self._registered_codes():
            return f"Registered {course.code}", True
        clicked.clear()
        return self._register_once(course, clicked)

    def _open_unit_search(self, page):
        """Open the registration page and get to the box where the unit code is typed. On the real
        portal that page has a "Register Course" button that opens the box (the user presses it by
        hand); a page that already has the box is used as it is."""
        self._open(COURSE_REGISTRATION_URL, page)
        page.locator("table#tblGrid").wait_for(state="visible")
        unit_box = page.locator("input#reqUnit[name=reqUnit]")
        register = page.locator("input[name=Register]")
        # Wait for whichever shows up first (the button, or the box on a one-step page); a closed
        # registration has neither, and then the caller's own wait reports it.
        try:
            unit_box.or_(register).first.wait_for(state="visible")
        except PlaywrightTimeoutError:
            return unit_box
        if not unit_box.count():
            logger.info("Pressing the Register Course button")
            register.first.click()
        return unit_box

    def _search_unit(self, page, unit_code: str):
        """Open the unit box, look `unit_code` up and wait for its class list (form[name=frmSummary]).
        For a few courses (MPU34182 ...) the portal first asks "additional fee ... Proceed to register?"
        in a confirm box. Left unanswered, Playwright dismisses it (= Cancel) and the portal drops the
        search, so the list never comes. It is answered with OK here and the text is logged."""
        self._open_unit_search(page)

        def accept(dialog):
            logger.warning("Portal asked while looking up %s: %s (accepted)", unit_code, " ".join(dialog.message.split()))
            dialog.accept()

        page.on("dialog", accept)
        try:
            page.locator("input#reqUnit[name=reqUnit]").fill(unit_code)
            page.locator("input#reqUnit[name=reqUnit]").press("Enter")
            page.locator("form[name=frmSummary]").wait_for(state="visible")
        finally:
            page.remove_listener("dialog", accept)

    def _prepare_bid(self, page, course: Course):
        """Open the registration page in `page`, look the unit up and tick the wanted groups.
        None when ready to submit, else the reason it cannot be bid."""
        self._search_unit(page, course.code)

        selected = {}
        rows = page.locator("form[name=frmSummary] tr").all()
        for row in rows:
            self._check_cancellation()
            columns = row.locator("td")
            if columns.count() < 3:
                continue
            class_type = columns.nth(1).inner_text().strip()
            try:
                class_slot = int(columns.nth(2).inner_text().strip())
            except ValueError:
                continue
            if class_slot not in course.slots.get(class_type, []):
                continue
            checkbox = row.locator("input[name=reqMid]")
            if not checkbox.count():
                continue
            if class_type in selected:
                selected[class_type].uncheck()
            checkbox.check()
            selected[class_type] = checkbox

        required_types = {key for key, slots in course.slots.items() if slots}
        if set(selected) != required_types:
            return f"No available slots for {course.code}"
        return None

    @staticmethod
    def _click_submit(page, wait=True) -> list:
        """Click Submit (accepting the portal's alert). wait=False returns at once without waiting for
        the answer (several tabs). Returns the list the alert text will be put in."""
        dialog_message = []

        def handle_dialog(dialog):
            dialog_message.append(dialog.message)
            dialog.accept()

        page.once("dialog", handle_dialog)
        page.locator("input[name=Submit]").last.click(no_wait_after=not wait)
        return dialog_message

    def _bid_answer(self, page, course: Course, dialog_message: list, strict=False) -> tuple[str, bool]:
        """Read the portal's answer to a submitted bid (the alert text, or the expired page).
        strict: no answer in time is a timeout error (a click that waited would have raised one)."""
        self._check_cancellation()
        loaded = True
        try:
            # The portal reports failures in an alert on the result page.
            page.wait_for_load_state("domcontentloaded", timeout=WAIT_TIME_SHORT * 1000)
        except PlaywrightTimeoutError:
            loaded = False  # still waiting for the answer: do not read the page (see _session_gone)
        if self._session_gone(page, deep=loaded):
            # The answer to the bid is the expired page, not a result.
            self._is_logged_in = False
            raise SessionExpired("Session expired while submitting")
        if strict and not loaded and not dialog_message:
            raise PlaywrightTimeoutError(f"The portal did not answer the bid for {course.code} in time")
        message = dialog_message[0] if dialog_message else ""
        if "session expired" in message.lower():
            # Every portal page has a 360 s timer: alert("Session Expired !!!") then logout. If that alert is taken
            # for the answer to the bid, it is not a success (the real server-side expired answer is a redirect
            # script to sessionExpired.jsp and has no alert; it is caught by _session_gone above).
            self._is_logged_in = False
            raise SessionExpired("Session expired while submitting")
        save_page(page, f"register-result-{course.code}")
        if "valid class combination" in message.lower():
            return "Invalid timetable", False
        if "failed" in message.lower():
            return message, False
        return f"Registered {course.code}", True

    def _register_once(self, course: Course, clicked: list) -> tuple[str, bool]:
        page = self._ensure_page()
        failure = self._prepare_bid(page, course)
        if failure:
            return failure, False
        clicked.append(True)
        dialog_message = self._click_submit(page)
        return self._bid_answer(page, course, dialog_message)

    # ---- several tabs (option): the bids are sent together, one tab each, in the same login
    def _extra_tab(self):
        self._check_cancellation()
        page = self.context.new_page()
        page.set_default_timeout(WAIT_TIME_LONG * 1000)
        return page

    @staticmethod
    def _close_tabs(pages):
        for page in pages:
            try:
                page.close()
            except PlaywrightError:
                pass

    @_on_owner_thread
    def check_tabs(self, count: int) -> tuple[bool, str]:
        """Read-only: open the registration page in `count` tabs of this login and see that the portal
        keeps the session in all of them (and in the first tab afterwards). (ok, what was seen)."""
        self._ensure_page()
        extra = []
        try:
            for number in range(2, count + 1):
                tab = self._extra_tab()
                extra.append(tab)
                try:
                    self._open(COURSE_REGISTRATION_URL, tab)
                except SessionExpired:
                    return False, f"Tab {number} was logged out by the portal."
                if "notSupportTab" in tab.url:
                    return False, f"The portal refused tab {number} (multiple tabs not supported)."
            try:
                self._open(COURSE_REGISTRATION_URL)
            except SessionExpired:
                return False, "The first tab was logged out when the other tabs opened."
            return True, f"{count} tabs stayed logged in."
        finally:
            self._close_tabs(extra)

    def _tab_failed(self, tab, error) -> bool:
        """True when `error` means the session ended (else it is an ordinary failure of that bid)."""
        return isinstance(error, SessionExpired) or (
            isinstance(error, PlaywrightTimeoutError) and self._session_gone(tab, deep=False))

    @_on_owner_thread
    def register_batch(self, courses: list[Course]) -> list[tuple[str, bool]]:
        """Bid several courses at the same moment, one tab each: every tab looks its unit up and ticks
        its groups, then all Submit buttons are clicked one after the other and the answers read.
        One (message, success) per course, in order. A bid that may have reached the portal is never
        sent again before the registered list was read (same rule as register_course)."""
        results = {}
        extra = []
        expired = False
        try:
            tabs = []
            for index in range(len(courses)):
                tabs.append(self._ensure_page() if index == 0 else self._extra_tab())
                if index:
                    extra.append(tabs[-1])
            ready = []
            for course, tab in zip(courses, tabs):
                self._check_cancellation()
                try:
                    failure = self._prepare_bid(tab, course)
                except (SessionExpired, PlaywrightTimeoutError, PlaywrightError) as error:
                    if self._tab_failed(tab, error):
                        expired = True
                        break
                    results[course.code] = (f"Registration error: {error}", False)
                    continue
                if failure:
                    results[course.code] = (failure, False)
                else:
                    ready.append((course, tab))
            if not expired:  # nothing is sent once a tab found the session ended
                sent = []
                for course, tab in ready:
                    self._check_cancellation()
                    sent.append((course, tab, self._click_submit(tab, wait=False)))
                for course, tab, dialog_message in sent:
                    try:
                        results[course.code] = self._bid_answer(tab, course, dialog_message, strict=True)
                    except (SessionExpired, PlaywrightTimeoutError, PlaywrightError) as error:
                        if self._tab_failed(tab, error):
                            expired = True
                            break
                        results[course.code] = (f"Registration error: {error}", False)
        finally:
            self._close_tabs(extra)
        if expired:
            self._relogin()
            registered = self._registered_codes()
            for course in courses:
                if course.code in results:
                    continue
                if course.code in registered:
                    results[course.code] = (f"Registered {course.code}", True)
                else:
                    results[course.code] = self.register_course(course)  # one tab, with its own safeguards
        return [results[course.code] for course in courses]

    @_on_owner_thread
    def register_courses(self, courses: list[Course]) -> tuple[str, bool]:
        if not courses:
            return "No courses provided for registration", False
        results = []
        success = True
        for course in courses:
            self._check_cancellation()
            try:
                message, course_success = self.register_course(course)
            except SessionExpired as error:
                results.append(str(error))
                return "\n".join(results), False  # no session: the other courses cannot be bid either
            except (PlaywrightError, PlaywrightTimeoutError) as error:
                message, course_success = f"Registration error: {error}", False
            results.append(message)
            success = success and course_success
        return "\n".join(results), success

    @_on_owner_thread
    def _check_login_state(self) -> bool:
        """Leave the browser on the registration page with a valid session (log in again if needed)."""
        self.reset_cancellation()
        if not self.page or not self.student_id:
            return False
        try:
            for other in list(self.context.pages):
                if other is not self.page:
                    other.close()
            self._with_relogin(lambda: self._open(COURSE_REGISTRATION_URL))
            self._is_logged_in = True
            return True
        except Exception as error:  # noqa: BLE001
            logger.warning("Could not confirm the browser is logged in: %s", error)
            return False

    def park(self) -> bool:
        """Keep the browser open after a run, logged in. Returns True when it is logged in.
        The scraper is remembered until close_kept_browser() (next run or app exit)."""
        if not self.page:
            return False
        logged_in = False
        try:
            logged_in = self._check_login_state()
        except Exception as error:  # noqa: BLE001
            logger.warning("Could not keep the browser logged in: %s", error)
        with _KEPT_LOCK:
            _KEPT.append(self)
        return logged_in

    def cleanup(self):
        """Close the browser on its owner thread; safe to call from any thread."""
        self.cancel()  # make an in-flight operation stop at its next checkpoint
        try:
            self._owner.call(self._close_browser, timeout=CLEANUP_WAIT_SECONDS)
        except FutureTimeoutError:
            logger.warning("Playwright did not shut down within %s s", CLEANUP_WAIT_SECONDS)
        finally:
            self._owner.stop()

    def _close_browser(self):
        if self._is_cleaning_up:
            return
        self._is_cleaning_up = True
        try:
            if self.context:
                self.context.close()
            if self.browser:
                self.browser.close()
            if self._playwright:
                self._playwright.stop()
        finally:
            self.page = None
            self.context = None
            self.browser = None
            self._playwright = None
            self._is_logged_in = False
            self._is_cleaning_up = False
            self.reset_cancellation()
