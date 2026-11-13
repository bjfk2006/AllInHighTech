import http.client
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path

from binance_trader.hedge.web import credentials_match, issue_session, make_server, read_session, serve


class SessionTests(unittest.TestCase):
    def setUp(self):
        self._saved = {key: os.environ.get(key) for key in ("HEDGE_ADMIN_USER", "HEDGE_ADMIN_PASSWORD")}
        os.environ["HEDGE_ADMIN_USER"] = "fukai"
        os.environ["HEDGE_ADMIN_PASSWORD"] = "unit-test-password"

    def tearDown(self):
        for key, value in self._saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def test_token_roundtrip_and_tamper(self):
        secret = b"k" * 32
        token = issue_session("fukai", secret, now=1000)
        self.assertEqual(read_session(token, secret, now=1000), "fukai")
        self.assertIsNone(read_session(token + "ab", secret, now=1000))
        self.assertIsNone(read_session(token, secret, now=1000 + 13 * 3600))
        self.assertNotIn("unit-test-password", token)

    def test_wrong_password_rejected(self):
        self.assertTrue(credentials_match("fukai", "unit-test-password"))
        self.assertFalse(credentials_match("fukai", "wrong"))
        self.assertFalse(credentials_match("other", "unit-test-password"))

    def test_public_bind_and_reject_other_hosts(self):
        with tempfile.TemporaryDirectory() as tmp:
            server = make_server(str(Path(tmp) / "hedge.sqlite"), 0, host="0.0.0.0")
            try:
                self.assertEqual(server.server_address[0], "0.0.0.0")
            finally:
                server.server_close()
        with self.assertRaises(ValueError):
            serve("unused", "1.2.3.4", 9)


class GateTests(unittest.TestCase):
    def setUp(self):
        self._saved = {key: os.environ.get(key) for key in ("HEDGE_ADMIN_USER", "HEDGE_ADMIN_PASSWORD")}
        os.environ["HEDGE_ADMIN_USER"] = "fukai"
        os.environ["HEDGE_ADMIN_PASSWORD"] = "unit-test-password"
        self.tmp = tempfile.TemporaryDirectory()
        self.server = make_server(str(Path(self.tmp.name) / "hedge.sqlite"), 0)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.port = self.server.server_address[1]

    def tearDown(self):
        self.server.shutdown()
        self.thread.join(timeout=5)
        self.tmp.cleanup()
        for key, value in self._saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def request(self, method, path, body=None, cookie=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        headers = {}
        payload = None
        if body is not None:
            payload = json.dumps(body)
            headers["Content-Type"] = "application/json"
        if cookie:
            headers["Cookie"] = cookie
        connection.request(method, path, body=payload, headers=headers)
        response = connection.getresponse()
        raw = response.read()
        connection.close()
        return response.status, response.getheader("Location"), response.getheader("Set-Cookie"), raw

    def test_pages_and_api_require_login(self):
        status, location, cookie, body = self.request("GET", "/")
        self.assertEqual(status, 302)
        self.assertEqual(location, "/login")
        self.assertIsNone(cookie)
        status, _, _, body = self.request("GET", "/login")
        self.assertEqual(status, 200)
        self.assertIn("登录".encode(), body)
        status, _, _, body = self.request("GET", "/api/bootstrap")
        self.assertEqual(status, 401)
        self.assertNotIn(b"unit-test-password", body)
        status, _, cookie, body = self.request("POST", "/api/login", {"username": "fukai", "password": "wrong"})
        self.assertEqual(status, 401)
        self.assertIsNone(cookie)
        self.assertNotIn(b"wrong", body)
        status, _, cookie, body = self.request(
            "POST", "/api/login", {"username": "fukai", "password": "unit-test-password"}
        )
        self.assertEqual(status, 200)
        self.assertIn("hedge_session=", cookie)
        self.assertNotIn(b"unit-test-password", body)
        session = cookie.split(";", 1)[0]
        status, _, _, body = self.request("GET", "/api/bootstrap", cookie=session)
        self.assertEqual(status, 200)
        self.assertNotIn(b"unit-test-password", body)
        status, location, _, _ = self.request("GET", "/login", cookie=session)
        self.assertEqual(status, 302)
        self.assertEqual(location, "/")
        status, _, cleared, _ = self.request("POST", "/api/logout", cookie=session)
        self.assertEqual(status, 200)
        self.assertIn("Max-Age=0", cleared)
