"""Exercise the read-only LAN endpoint against a real IP-SAN TLS certificate."""
import http.client
import io
import json
from pathlib import Path
import secrets
import ssl
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "orchestration"))
import board_server as board


def new_pin():
    return str(100000 + secrets.randbelow(900000))


class BoardAccessTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        (self.home / "config").mkdir()
        self.page = self.home / ".lavish/ai-kit-overview/index.html"
        self.page.parent.mkdir(parents=True)
        self.page.write_text("<head></head><main>private first snapshot</main>")
        self.pin = new_pin()
        self.rotate(self.pin)

    def rotate(self, value):
        with patch("sys.stdin", io.StringIO(value + "\n")):
            board.set_pin(self.home)

    def test_tls_login_read_refresh_rotate_and_path_isolation(self):
        self.check_board_transport("https")

    def test_http_login_and_cookie_without_a_certificate(self):
        self.check_board_transport("http")
        self.assertFalse((self.home / "config/ai-kit-board-access/tls.key").exists())

    def check_board_transport(self, scheme):
        with patch("socket.getfqdn", side_effect=AssertionError("A direct-IP board must not require DNS")), \
                board.create_server(self.home, "127.0.0.1", 0, "127.0.0.1", scheme=scheme) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                connect = http.client.HTTPConnection
                options = {}
                if scheme == "https":
                    connect = http.client.HTTPSConnection
                    cert = self.home / "config/ai-kit-board-access/tls-127.0.0.1.crt"
                    options["context"] = ssl.create_default_context(cafile=str(cert))
                self.assertEqual(server.origin, f"{scheme}://127.0.0.1:{server.server_port}")

                def request(method, path=board.ROUTE, body=None, **headers):
                    client = connect("127.0.0.1", server.server_port, timeout=3, **options)
                    try:
                        client.request(method, path, body=body, headers=headers)
                        response = client.getresponse()
                        return response.status, dict(response.getheaders()), response.read()
                    finally:
                        client.close()
                status, headers, page = request("GET")
                self.assertEqual(status, 401)
                self.assertEqual(headers["Cache-Control"], "no-store")
                self.assertEqual(headers["Referrer-Policy"], "same-origin")
                self.assertNotIn(b"private first snapshot", page)
                self.assertNotIn(b"http-equiv", page)
                self.assertEqual(request("GET", path="/.lavish/ai-kit-overview/index.html")[0], 404)
                self.assertEqual(request("GET", path=board.ROUTE.rstrip("/"))[1]["Location"], board.ROUTE)
                form = {"Content-Type": "application/x-www-form-urlencoded"}
                other = "http://example.invalid"
                self.assertEqual(request("POST", body="pin="+self.pin, Origin=other,
                                         **{"X-Forwarded-Host": "example.invalid", **form})[0], 403)
                status, _, page = request("POST", body="pin="+self.pin, Origin="null", **form)
                self.assertEqual(status, 403)
                self.assertIn(b"board sign-in page", page)
                status, headers, page = request("POST", body="pin=wrong", Origin=server.origin, **form)
                self.assertEqual(status, 403)
                self.assertEqual(headers["Referrer-Policy"], "same-origin")
                self.assertIn(b"Incorrect PIN", page)
                status, headers, _ = request("POST", body="pin="+self.pin, Origin=server.origin, **form)
                self.assertEqual(status, 303)
                cookie = headers["Set-Cookie"]
                for attr in ("HttpOnly", "SameSite=Strict"):
                    self.assertIn(attr, cookie)
                self.assertEqual("; Secure" in cookie, scheme == "https")
                self.assertEqual(cookie.startswith("__Secure-"), scheme == "https")
                auth = {"Cookie": cookie.split(";")[0]}
                status, headers, page = request("GET", **auth)
                self.assertEqual(status, 200)
                self.assertIn(b"private first snapshot", page)
                self.assertIn(b'http-equiv="refresh"', page)
                self.page.write_text("second snapshot")
                self.assertEqual(request("GET", **auth)[2], b"second snapshot")
                self.assertEqual(request("GET", path=board.ROUTE+"../config/pin.json", **auth)[0], 404)
                self.page.unlink()
                self.page.symlink_to(self.home / "config/ai-kit-board-access/pin.json")
                self.assertEqual(request("GET", **auth)[0], 503)
                self.rotate(new_pin())
                self.assertEqual(request("GET", **auth)[0], 401)
            finally:
                server.shutdown()
                thread.join()

    def test_global_attempt_limit_survives_new_clients(self):
        access = board.Access(self.home)
        wrong = "1" if self.pin[0] == "0" else "0"
        wrong += self.pin[1:]
        for _ in range(board.MAX_FAILURES):
            self.assertEqual(access.login(wrong)[0], 403)
        self.assertEqual(access.login(self.pin)[0], 429)
        with patch.object(board.time, "monotonic", return_value=board.time.monotonic()+board.GUESS_WINDOW+1):
            code, token = access.login(self.pin)
            self.assertEqual(code, 303)
            self.assertTrue(access.verify_session(token))
        with patch.object(board.time, "monotonic", return_value=board.time.monotonic()+board.GUESS_WINDOW+board.SESSION_SECONDS+2):
            self.assertFalse(access.verify_session(token))

    def test_verifier_is_private_and_invalid_pin_preserves_it(self):
        path = self.home / "config/ai-kit-board-access/pin.json"
        saved = json.loads(path.read_text())
        self.assertEqual(set(saved), {"salt", "verifier"})
        self.assertEqual(len(bytes.fromhex(saved["verifier"])), 32)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        with self.assertRaises(ValueError):
            self.rotate("invalid")
        self.assertEqual(saved, json.loads(path.read_text()))
        with self.assertRaises(ValueError):
            board.create_server(self.home, "0.0.0.0", 0, "0.0.0.0")


if __name__ == "__main__":
    unittest.main()
