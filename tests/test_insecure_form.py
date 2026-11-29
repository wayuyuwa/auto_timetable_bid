"""Chrome's "Form is not secure" page (an https page whose form goes to http) is clicked through.

    venv\\Scripts\\python -m unittest tests/test_insecure_form.py

The page only shows for a non-local address in a visible-style browser, so the test serves an https
page on this PC's own network address (self-signed certificate made with openssl) and uses Chromium's
new headless mode. It is skipped when openssl, a network address or Chromium is missing.
"""

import http.server
import os
import shutil
import socket
import ssl
import subprocess
import tempfile
import threading
import unittest

from tests.test_plan_runner import SERVER  # noqa: F401 - sets UTAR_BASE_URL first

from playwright.sync_api import sync_playwright  # noqa: E402

from src.scrapers.playwright_scraper import UPGRADE_FORM_SCRIPT, dismiss_insecure_form  # noqa: E402
from src.utils import browser_setup  # noqa: E402


def own_address():
    try:
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        probe.connect(("10.255.255.255", 1))
        address = probe.getsockname()[0]
        probe.close()
        return None if address.startswith("127.") else address
    except OSError:
        return None


ADDRESS = own_address()
READY = bool(shutil.which("openssl") and ADDRESS and browser_setup.chromium_status()["installed"])


class Receiver(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"<html><title>HTTP RECEIVED</title>received</html>")

    do_GET = do_POST

    def log_message(self, *args):
        pass


@unittest.skipUnless(READY, "needs openssl, a network address and Playwright Chromium")
class InsecureFormTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        folder = tempfile.mkdtemp(prefix="utar_tls_")
        cls.addClassCleanup(shutil.rmtree, folder, True)
        key, cert = os.path.join(folder, "k.pem"), os.path.join(folder, "c.pem")
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", key, "-out", cert,
                        "-days", "2", "-subj", "/CN=localhost"], check=True, capture_output=True)
        plain = http.server.ThreadingHTTPServer(("0.0.0.0", 0), Receiver)
        threading.Thread(target=plain.serve_forever, daemon=True).start()
        cls.addClassCleanup(plain.shutdown)

        class Page(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"<html><title>HTTPS RECEIVED</title>received</html>")

            def do_GET(self):
                port = self.server.server_port if self.path == "/same" else plain.server_port
                body = (f"<html><title>HTTPS PAGE</title><form id=f method=post action='http://{ADDRESS}:"
                        f"{port}/x'><input name=a value=1></form>"
                        "<script>document.getElementById('f').submit()</script></html>").encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        secure = http.server.ThreadingHTTPServer(("0.0.0.0", 0), Page)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cert, key)
        secure.socket = context.wrap_socket(secure.socket, server_side=True)
        threading.Thread(target=secure.serve_forever, daemon=True).start()
        cls.addClassCleanup(secure.shutdown)
        cls.url = f"https://{ADDRESS}:{secure.server_port}/"

    def open_page(self, path="", upgrade=False):
        playwright = sync_playwright().start()
        self.addCleanup(playwright.stop)
        browser = playwright.chromium.launch(headless=True, channel="chromium")
        self.addCleanup(browser.close)
        context = browser.new_context(ignore_https_errors=True)
        if upgrade:
            context.add_init_script(UPGRADE_FORM_SCRIPT)
        page = context.new_page()
        try:
            page.goto(self.url + path, wait_until="domcontentloaded", timeout=8000)
        except Exception:  # noqa: BLE001 - the navigation is replaced by Chrome's page
            pass
        page.wait_for_timeout(1500)
        return page

    def test_the_warning_page_is_clicked_through(self):
        page = self.open_page()
        self.assertEqual(page.title(), "Form is not secure")  # the problem is really there
        self.assertTrue(dismiss_insecure_form(page))
        page.wait_for_timeout(1500)
        self.assertEqual(page.title(), "HTTP RECEIVED")

    def test_a_form_to_http_on_the_same_host_is_sent_to_https_instead(self):
        page = self.open_page("same", upgrade=True)
        self.assertEqual(page.title(), "HTTPS RECEIVED")  # no warning page, and it arrived over https
        self.assertTrue(page.url.startswith("https://"))

    def test_without_the_upgrade_the_same_form_is_stopped(self):
        page = self.open_page("same")
        self.assertEqual(page.title(), "Form is not secure")

    def test_a_form_to_another_http_port_is_not_rewritten(self):
        page = self.open_page("", upgrade=True)  # target is the plain server on another port: left alone
        self.assertEqual(page.title(), "Form is not secure")

    def test_an_ordinary_page_is_left_alone(self):
        page = self.open_page()
        dismiss_insecure_form(page)
        page.wait_for_timeout(1500)
        self.assertFalse(dismiss_insecure_form(page))  # nothing to click any more


if __name__ == "__main__":
    unittest.main()
