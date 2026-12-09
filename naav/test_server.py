"""End-to-end tests for Naav over HTTP with the mock backend.

python3 -m unittest naav.test_server
"""

import hashlib
import hmac
import json
import os
import re
import tempfile
import threading
import time
import unittest
import urllib.request

from . import config as settings
from . import payments, server
from .client import Naav, NaavError
from .config import MICRO


class Base(unittest.TestCase):
    overrides = {}

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        config = {**settings.load(), "backend": "mock", "payments": "fake",
                  "db": os.path.join(cls.tmp.name, "t.db"), "max_pcs": 2, "rate_per_minute": 0,
                  "login_per_minute": 0, "require_verify": False, "port": 0, **cls.overrides}  # fmt: skip
        cls.service = server.build(config)
        cls.httpd = server.serve(cls.service)
        cls.url = f"http://127.0.0.1:{cls.httpd.server_address[1]}"
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()
        Naav(cls.url).signup("root@example.com", "correct-horse")  # first account: admin

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.tmp.cleanup()

    def user(self, email):
        client = Naav(self.url)
        client.signup(email, "correct-horse")
        return client

    def login(self, email, password="correct-horse"):
        token = Naav(self.url).request(
            "POST", "/v1/auth/login", {"email": email, "password": password}
        )["token"]
        return Naav(self.url, token)

    def code(self, call):
        with self.assertRaises(NaavError) as caught:
            call()
        return caught.exception.code


class Flow(Base):
    def test_full_flow(self):
        alice = self.user("alice@example.com")
        self.assertTrue(alice.api_key.startswith("nv_live_"))
        pc = alice.create_pc(cpu=1, memory_gib=2, ttl=600)
        self.assertEqual(pc["status"], "running")
        self.assertIn("mock: bash -lc 'echo hi'", alice.run(pc["id"], "echo hi")["stdout"])
        job = alice.run(pc["id"], ["sleep", "5"], detach=True)["job"]
        self.assertEqual(alice.job(pc["id"], job)["state"], "exited")
        self.assertIn("sleep 5", alice.job_logs(pc["id"], job))
        self.assertEqual(len(alice.jobs(pc["id"])), 1)
        alice.upload(pc["id"], "/workspace/a.txt", b"hello")
        self.assertEqual(alice.download(pc["id"], "/workspace/a.txt"), b"hello")
        self.assertEqual(alice.stop(pc["id"])["status"], "stopped")
        self.assertEqual(self.code(lambda: alice.run(pc["id"], "ls")), "not_running")
        self.assertEqual(alice.resume(pc["id"], ttl=600)["status"], "running")
        alice.delete_pc(pc["id"])
        self.assertEqual(alice.list_pcs(), [])

    def test_isolation_and_quota(self):
        bob = self.user("bob@example.com")
        eve = self.user("eve@example.com")
        pc = bob.create_pc()
        self.assertEqual(self.code(lambda: eve.run(pc["id"], "id")), "not_found")
        bob.create_pc()
        self.assertEqual(self.code(bob.create_pc), "quota")
        self.assertEqual(self.code(lambda: bob.create_pc(cpu=999)), "bad_request")

    def test_keys_and_sessions(self):
        self.assertEqual(
            self.code(lambda: Naav(self.url, "nv_live_wrong").list_pcs()), "unauthorized"
        )
        self.user("carol@example.com")
        self.assertEqual(self.code(lambda: self.login("carol@example.com", "nope")), "bad_login")
        session = self.login("carol@example.com")
        bot = Naav(self.url, session.request("POST", "/v1/keys", {"name": "bot"})["apiKey"])
        self.assertEqual(bot.me()["email"], "carol@example.com")
        key_id = [k for k in session.request("GET", "/v1/keys")["keys"] if k["name"] == "bot"][0][
            "id"
        ]
        session.request("DELETE", f"/v1/keys/{key_id}")
        self.assertEqual(self.code(bot.me), "unauthorized")
        session.request("POST", "/v1/auth/logout")
        self.assertEqual(self.code(session.me), "unauthorized")

    def test_password_reset_and_change(self):
        self.user("dave@example.com")
        old_session = self.login("dave@example.com")
        Naav(self.url).request("POST", "/v1/auth/forgot", {"email": "dave@example.com"})
        Naav(self.url).request(
            "POST", "/v1/auth/forgot", {"email": "nobody@example.com"}
        )  # same answer
        mail = self.service.mailer.sent[-1]
        self.assertEqual(mail["to"], "dave@example.com")
        token = re.search(r"reset=([\w-]+)", mail["text"]).group(1)
        Naav(self.url).request(
            "POST", "/v1/auth/reset", {"token": token, "password": "new-password-1"}
        )
        self.assertEqual(self.code(old_session.me), "unauthorized")  # sessions revoked
        self.assertEqual(
            self.code(
                lambda: Naav(self.url).request(
                    "POST", "/v1/auth/reset", {"token": token, "password": "x" * 9}
                )
            ),
            "bad_token",
        )  # single use
        session = self.login("dave@example.com", "new-password-1")
        self.assertEqual(
            self.code(
                lambda: session.request(
                    "POST", "/v1/account/password", {"current": "bad", "password": "x" * 9}
                )
            ),
            "bad_login",
        )
        session.request(
            "POST", "/v1/account/password", {"current": "new-password-1", "password": "third-pass"}
        )
        self.login("dave@example.com", "third-pass")

    def test_billing_and_metering(self):
        frank = self.user("frank@example.com")
        self.assertEqual(frank.billing()["balance"], 1)
        pc = frank.create_pc(cpu=2, memory_gib=4, ttl=7200)  # $0.10/hour
        row = self.service.store.one("SELECT * FROM pcs WHERE id = ?", pc["id"])
        self.service.store.run(
            "UPDATE pcs SET metered_at = ? WHERE id = ?", row["metered_at"] - 1800, pc["id"]
        )
        self.service.meter()
        billing = frank.billing()
        self.assertAlmostEqual(billing["balance"], 0.95, places=3)
        self.assertAlmostEqual(billing["burnPerHour"], 0.10)
        self.assertAlmostEqual(billing["usage"][0]["hours"], 0.5, places=1)
        # Running out of credit stops the PC and blocks new ones.
        self.service.store.run("UPDATE users SET balance = 0 WHERE email = 'frank@example.com'")
        self.service.meter()
        self.assertEqual(frank.list_pcs()[0]["status"], "stopped")
        self.assertEqual(self.code(frank.create_pc), "insufficient_credit")
        self.assertEqual(self.code(lambda: frank.resume(pc["id"])), "insufficient_credit")
        self.assertIn("stopped", self.service.mailer.sent[-1]["subject"])
        # Fake payments top up.
        order = frank.request("POST", "/v1/billing/orders", {"amount": 500})
        self.assertEqual(order["amountMinor"], 50000)
        frank.request(
            "POST",
            "/v1/billing/verify",
            {"orderId": order["orderId"], "paymentId": "p", "signature": "fake"},
        )
        frank.request(
            "POST",
            "/v1/billing/verify",
            {"orderId": order["orderId"], "paymentId": "p", "signature": "fake"},
        )
        self.assertEqual(frank.billing()["balance"], 500)  # credited once
        self.assertEqual(frank.resume(pc["id"])["status"], "running")

    def test_expiry_and_reconcile(self):
        gina = self.user("gina@example.com")
        keep = gina.create_pc(ttl=600)
        gone = gina.create_pc(ttl=600, disposable=True)
        self.service.store.run(
            "UPDATE pcs SET expires_at = 1 WHERE id IN (?, ?)", keep["id"], gone["id"]
        )
        self.service.meter()
        states = {p["id"]: p["status"] for p in gina.list_pcs()}
        self.assertEqual(states, {keep["id"]: "stopped"})
        # A box deleted behind Naav's back is noticed.
        handle = self.service.store.one("SELECT handle FROM pcs WHERE id = ?", keep["id"])["handle"]
        del self.service.backend.boxes[handle]
        self.service.reconcile()
        self.assertEqual(gina.list_pcs(), [])

    def test_admin(self):
        admin = self.login("root@example.com")
        target = self.user("hank@example.com")
        hank = [
            u
            for u in admin.request("GET", "/v1/admin/users")["users"]
            if u["email"] == "hank@example.com"
        ][0]
        self.assertEqual(self.code(lambda: target.request("GET", "/v1/admin/users")), "forbidden")
        admin.request("POST", f"/v1/admin/users/{hank['id']}", {"credit": 50})
        self.assertEqual(target.billing()["balance"], 51)
        pc = target.create_pc()
        self.assertTrue(
            any(p["id"] == pc["id"] for p in admin.request("GET", "/v1/admin/pcs")["pcs"])
        )
        admin.request("POST", f"/v1/admin/users/{hank['id']}", {"disabled": True})
        self.assertEqual(self.code(target.me), "disabled")
        self.assertGreater(admin.request("GET", "/v1/admin/stats")["users"], 0)
        self.assertTrue(admin.request("GET", "/v1/admin/audit")["audit"])

    def test_desktop_proxy(self):
        ivy = self.user("ivy@example.com")
        pc = ivy.create_pc()
        opened = ivy.request("POST", f"/v1/pcs/{pc['id']}/desktop", {})
        # Without the cookie the proxy refuses.
        with self.assertRaises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(self.url + opened["url"])
        self.assertEqual(caught.exception.code, 403)
        token = self.service.desktops.tokens and next(iter(self.service.desktops.tokens))
        request = urllib.request.Request(
            self.url + opened["url"], headers={"Cookie": f"naav_desktop={token}"}
        )
        with urllib.request.urlopen(request) as response:
            self.assertIn(b"developer@", response.read())
        self.assertTrue(ivy.list_pcs()[0]["desktop"])
        ivy.stop(pc["id"])
        self.assertFalse(self.service.desktops.active())


class Verification(Base):
    overrides = {"require_verify": True}

    def test_email_verification(self):
        jo = self.user("jo@example.com")
        self.assertFalse(jo.me()["verified"])
        self.assertEqual(self.code(jo.create_pc), "verify_email")
        token = re.search(r"verify=([\w-]+)", self.service.mailer.sent[-1]["text"]).group(1)
        Naav(self.url).request("POST", "/v1/auth/verify", {"token": token})
        self.assertTrue(jo.me()["verified"])
        jo.create_pc()


class RazorpaySignatures(unittest.TestCase):
    def test_checkout_and_webhook(self):
        provider = payments.Razorpay("rzp_test_x", "secret", "hook")
        good = hmac.new(b"secret", b"order_1|pay_1", hashlib.sha256).hexdigest()
        self.assertTrue(provider.verify_checkout("order_1", "pay_1", good))
        self.assertFalse(provider.verify_checkout("order_1", "pay_2", good))
        body = json.dumps({"event": "order.paid"}).encode()
        self.assertTrue(
            provider.verify_webhook(body, hmac.new(b"hook", body, hashlib.sha256).hexdigest())
        )
        self.assertFalse(provider.verify_webhook(body, "bad"))

    def test_stripe_webhook(self):
        provider = payments.Stripe("sk_test_x", "whsec_x")
        body = json.dumps(
            {"type": "checkout.session.completed",
             "data": {"object": {"id": "cs_1", "payment_status": "paid", "payment_intent": "pi_1"}}}
        ).encode()  # fmt: skip
        stamp = str(int(time.time()))
        good = hmac.new(b"whsec_x", stamp.encode() + b"." + body, hashlib.sha256).hexdigest()
        self.assertEqual(
            provider.webhook(body, {"Stripe-Signature": f"t={stamp},v1={good}"}), [("cs_1", "pi_1")]
        )
        with self.assertRaises(Exception):
            provider.webhook(body, {"Stripe-Signature": f"t={stamp},v1=bad"})
        old = str(int(time.time()) - 3600)
        stale = hmac.new(b"whsec_x", old.encode() + b"." + body, hashlib.sha256).hexdigest()
        self.assertFalse(provider.verify_webhook(body, f"t={old},v1={stale}"))

    def test_money(self):
        self.assertEqual(settings.money(1234 * MICRO // 100), "$12.34")
        self.assertEqual(settings.money(MICRO // 1000), "$0.0010")
        self.assertEqual(settings.money(5 * MICRO, "INR"), "₹5.00")


if __name__ == "__main__":
    unittest.main()
