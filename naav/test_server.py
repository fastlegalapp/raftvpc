"""End-to-end tests for Naav over HTTP with the mock backend.

    python3 -m unittest naav/test_server.py
"""

import os
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from naav import server  # noqa: E402
from naav.client import Naav, NaavError  # noqa: E402


class NaavTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        config = {**server.CONFIG, "backend": "mock", "db": os.path.join(cls.tmp.name, "t.db"),
                  "max_pcs": 2, "rate_per_minute": 0}  # fmt: skip
        handler = type("H", (server.Handler,), {"service": server.build(config)})
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        cls.url = f"http://127.0.0.1:{cls.httpd.server_address[1]}"
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.tmp.cleanup()

    def user(self, email):
        client = Naav(self.url)
        client.signup(email, "correct-horse")
        return client

    def test_full_flow(self):
        alice = self.user("alice@example.com")
        self.assertTrue(alice.api_key.startswith("nv_live_"))
        pc = alice.create_pc(cpu=1, memory_gib=2, ttl=600)
        self.assertEqual(pc["status"], "running")
        self.assertIn("mock: bash -lc 'echo hi'", alice.run(pc["id"], "echo hi")["stdout"])
        job = alice.run(pc["id"], ["sleep", "5"], detach=True)["job"]
        self.assertEqual(alice.job(pc["id"], job)["state"], "exited")
        alice.upload(pc["id"], "/workspace/a.txt", b"hello")
        self.assertEqual(alice.download(pc["id"], "/workspace/a.txt"), b"hello")
        self.assertEqual(alice.stop(pc["id"])["status"], "stopped")
        self.assertEqual(alice.resume(pc["id"], ttl=600)["status"], "running")
        alice.delete_pc(pc["id"])
        self.assertEqual(alice.list_pcs(), [])

    def test_isolation_and_quota(self):
        bob = self.user("bob@example.com")
        eve = self.user("eve@example.com")
        pc = bob.create_pc()
        with self.assertRaises(NaavError) as caught:
            eve.run(pc["id"], "id")
        self.assertEqual(caught.exception.status, 404)
        bob.create_pc()
        with self.assertRaises(NaavError) as caught:
            bob.create_pc()
        self.assertEqual(caught.exception.code, "quota")
        with self.assertRaises(NaavError):
            bob.create_pc(cpu=999)

    def test_auth(self):
        with self.assertRaises(NaavError) as caught:
            Naav(self.url, "nv_live_wrong").list_pcs()
        self.assertEqual(caught.exception.status, 401)
        self.user("carol@example.com")
        with self.assertRaises(NaavError) as caught:
            Naav(self.url).request("POST", "/v1/auth/login", {"email": "carol@example.com", "password": "nope"})
        self.assertEqual(caught.exception.status, 401)
        login = Naav(self.url).request(
            "POST", "/v1/auth/login", {"email": "carol@example.com", "password": "correct-horse"}
        )
        session = Naav(self.url, login["token"])
        key = session.request("POST", "/v1/keys", {"name": "bot"})["apiKey"]
        bot = Naav(self.url, key)
        self.assertEqual(bot.me()["email"], "carol@example.com")
        key_id = [k for k in session.request("GET", "/v1/keys")["keys"] if k["name"] == "bot"][0]["id"]
        session.request("DELETE", f"/v1/keys/{key_id}")
        with self.assertRaises(NaavError):
            bot.me()


if __name__ == "__main__":
    unittest.main()
