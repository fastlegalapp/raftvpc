"""End-to-end tests for Naav over HTTP with the mock backend.

python3 -m unittest naav.test_server
"""

import base64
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
from . import payments, plans, server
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
        cls.service.config["public_url"] = cls.url
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()
        Naav(cls.url).signup("root@example.com", "correct-horse")  # first account: admin

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.service.store.close_thread()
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

    def test_ai_bots_need_a_domain(self):
        mo = self.user("mo@example.com")
        self.assertFalse(mo.me()["botsAvailable"])
        self.assertEqual(
            self.code(lambda: mo.request("POST", "/v1/pcs", {"bots": True})), "bots_off"
        )

    def test_desktop_proxy(self):
        ivy = self.user("ivy@example.com")
        pc = ivy.create_pc()
        opened = ivy.request("POST", f"/v1/pcs/{pc['id']}/desktop", {})
        self.assertTrue(opened["url"].startswith("/d/"))
        # A made-up token is refused; the real link works without any credentials.
        with self.assertRaises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(self.url + "/d/" + "x" * 32 + "/vnc.html")
        self.assertEqual(caught.exception.code, 403)
        with urllib.request.urlopen(self.url + opened["url"]) as response:
            self.assertIn(b"developer@", response.read())
        self.assertTrue(ivy.list_pcs()[0]["desktop"])
        ivy.stop(pc["id"])
        self.assertFalse(self.service.desktops.active())
        with self.assertRaises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(self.url + opened["url"])
        self.assertEqual(caught.exception.code, 403)


class BoatApi(Base):
    """The calls OpenMausBot makes, in the order it makes them (see boat.py)."""

    def boat(self, key, method, path, body=None, headers=None, raw=False):
        data = (
            None
            if body is None
            else (body if isinstance(body, bytes) else json.dumps(body).encode())
        )
        request = urllib.request.Request(
            self.url + "/api/v1" + path if not path.startswith("http") else path,
            data=data,
            method=method,
            headers={
                "authorization": f"Bearer {key}",
                "content-type": "application/json",
                **(headers or {}),
            },
        )
        try:
            with urllib.request.urlopen(request) as response:
                content = response.read()
                return response.status, content if raw else json.loads(content)
        except urllib.error.HTTPError as error:
            content = error.read()
            return error.code, json.loads(content) if content.startswith(b"{") else content

    def ready(self, key, sandbox):
        for _ in range(100):
            status, body = self.boat(key, "GET", f"/sandboxes/{sandbox}")
            if body["sandbox"]["state"] == "ready":
                return body["sandbox"]
            time.sleep(0.05)
        self.fail(f"{sandbox} never became ready: {body}")

    def test_openmausbot_lifecycle(self):
        key = self.user("bot@example.com").api_key
        # Settings -> verify token
        self.assertEqual(self.boat(key, "GET", "/sandboxes?limit=1")[0], 200)
        self.assertEqual(self.boat("boat_wrong", "GET", "/sandboxes?limit=1")[0], 401)
        # Create, idempotently
        idem = {"Idempotency-Key": "8a6e0804-2bd0-4672-b79f-d97a2b7c7c6e"}
        status, created = self.boat(
            key, "POST", "/sandboxes", {"ttlSeconds": 28800, "noEnv": True}, idem
        )
        self.assertEqual(status, 202)
        sandbox = created["sandbox"]["id"]
        self.assertRegex(sandbox, r"^bx_[23456789abcdefghjkmnpqrstuvwxyz]{8}$")
        again = self.boat(key, "POST", "/sandboxes", {"ttlSeconds": 28800, "noEnv": True}, idem)[1]
        self.assertEqual(again["sandbox"]["id"], sandbox)
        self.assertEqual(
            self.boat(key, "PATCH", f"/sandboxes/{sandbox}", {"name": "ogb-abc-bot-123456"})[0], 200
        )
        self.assertEqual(self.ready(key, sandbox)["name"], "ogb-abc-bot-123456")
        listed = self.boat(key, "GET", "/sandboxes?limit=200")[1]
        self.assertEqual([s["id"] for s in listed["sandboxes"]], [sandbox])
        self.assertIsNone(listed["pageInfo"]["nextCursor"])
        # Desktop link (create fails without it) works without the key
        desktop = self.boat(key, "POST", f"/sandboxes/{sandbox}/desktop?vnc=1")[1]["desktopUrl"]
        with urllib.request.urlopen(desktop) as response:
            self.assertIn(b"developer@", response.read())
        # Commands
        result = self.boat(key, "POST", f"/sandboxes/{sandbox}/commands", {"command": "echo hi"})[1]
        self.assertEqual((result["exitCode"], result["stdout"]), (0, "hi\n"))
        slow = self.boat(key, "POST", f"/sandboxes/{sandbox}/commands", {"command": "sleep 40"})
        self.assertEqual(slow[0], 200)
        self.assertEqual(
            (slow[1]["exitCode"], slow[1]["timedOut"], slow[1]["signal"]), (143, True, "SIGTERM")
        )
        started = self.boat(
            key, "POST", f"/sandboxes/{sandbox}/commands", {"command": "make", "detached": True}
        )[1]
        self.assertEqual(started["processId"], 1)
        process = self.boat(key, "GET", f"/sandboxes/{sandbox}/commands/1?tailBytes=12000")[1]
        self.assertIs(process["running"], False)
        self.assertEqual((process["status"], process["exitCode"]), ("exited", 0))
        self.assertEqual(
            self.boat(key, "GET", f"/sandboxes/{sandbox}/commands/99?tailBytes=1")[0], 404
        )
        # Screenshot: the command, then the raw bytes, then the base64 fallback
        shot = self.boat(
            key,
            "POST",
            f"/sandboxes/{sandbox}/commands",
            {"command": "scrot ...; test -s f && echo captured"},
        )
        self.assertIn("captured", shot[1]["stdout"])
        handle = self.service.store.one("SELECT handle FROM pcs WHERE boat_id = ?", sandbox)[
            "handle"
        ]
        self.service.backend.files[(handle, "/tmp/ogb-panel.jpg")] = b"\xff\xd8jpeg"
        self.assertEqual(
            self.boat(
                key, "GET", f"/sandboxes/{sandbox}/artifacts?path=/tmp/ogb-panel.jpg", raw=True
            )[1],
            b"\xff\xd8jpeg",
        )
        read = self.boat(
            key, "GET", f"/sandboxes/{sandbox}/files?path=/tmp/ogb-panel.jpg&encoding=base64"
        )[1]
        self.assertEqual((read["content"], read["size"]), ("/9hqcGVn", 6))
        self.assertEqual(
            self.boat(key, "GET", f"/sandboxes/{sandbox}/artifacts?path=/nope")[0], 404
        )
        # Copy links: relative paths land in /home/user (really /home/developer)
        up = self.boat(
            key,
            "POST",
            f"/sandboxes/{sandbox}/files/upload-url",
            {"path": "work/q.sql", "ttlSeconds": 300},
        )[1]
        self.assertEqual((up["method"], up["path"]), ("PUT", "/home/user/work/q.sql"))
        put = urllib.request.Request(up["url"], data=b"select 1", method="PUT")
        with urllib.request.urlopen(put) as response:
            self.assertEqual(response.status, 200)
        self.assertEqual(
            self.service.backend.files[(handle, "/home/developer/work/q.sql")], b"select 1"
        )
        down = self.boat(
            key,
            "POST",
            f"/sandboxes/{sandbox}/files/download-url",
            {"path": "/home/user/work/q.sql"},
        )[1]
        self.assertEqual(down["method"], "GET")
        with urllib.request.urlopen(down["url"]) as response:
            self.assertEqual(response.read(), b"select 1")
        # Sleep and wake
        self.assertEqual(self.boat(key, "POST", f"/sandboxes/{sandbox}/stop")[0], 200)
        self.assertEqual(
            self.boat(key, "GET", f"/sandboxes/{sandbox}")[1]["sandbox"]["state"], "archived"
        )
        self.assertEqual(self.boat(key, "POST", f"/sandboxes/{sandbox}/stop")[0], 200)
        self.assertEqual(
            self.boat(key, "PATCH", f"/sandboxes/{sandbox}", {"name": "ogb-set-aside-2026-12-09"})[
                0
            ],
            200,
        )
        self.assertIn(self.boat(key, "POST", f"/sandboxes/{sandbox}/resume")[0], (202, 409))
        self.assertIn(self.boat(key, "POST", f"/sandboxes/{sandbox}/resume")[0], (200, 202, 409))
        self.ready(key, sandbox)
        # Delete
        status, deleting = self.boat(
            key, "DELETE", f"/sandboxes/{sandbox}", headers={"X-Ascii-Confirm-Delete": sandbox}
        )
        self.assertEqual(status, 202)
        self.assertRegex(deleting["operation"]["id"], r"^bdop_[0-9a-f]{32}$")
        self.assertEqual(
            (deleting["operation"]["targetId"], deleting["operation"]["status"]),
            (sandbox, "completed"),
        )
        self.assertEqual(self.boat(key, "GET", f"/sandboxes/{sandbox}")[0], 404)
        self.assertEqual(self.boat(key, "GET", "/sandboxes")[1]["sandboxes"], [])

    def test_boat_errors_and_billing(self):
        client = self.user("broke@example.com")
        key = client.api_key
        # Other people's sandboxes are invisible.
        other = self.user("other@example.com").api_key
        sandbox = self.boat(other, "POST", "/sandboxes", {})[1]["sandbox"]["id"]
        status, body = self.boat(key, "GET", f"/sandboxes/{sandbox}")
        self.assertEqual(status, 404)
        self.assertEqual(
            (body["ok"], body["code"], body["error"]["code"]), (False, "not_found", "not_found")
        )
        # Out of credit: 402 with a billing link.
        self.service.store.run("UPDATE users SET balance = 0 WHERE email = 'broke@example.com'")
        status, body = self.boat(key, "POST", "/sandboxes", {})
        self.assertEqual(status, 402)
        self.assertTrue(body["error"]["details"]["billingUrl"].endswith("/app#billing"))
        # Agent PCs are ordinary Naav PCs, sized for a desktop agent.
        mine = self.service.store.one("SELECT kind, cpu FROM pcs WHERE boat_id = ?", sandbox)
        self.assertEqual((mine["kind"], mine["cpu"]), ("agent", 2))


class AiBots(Base):
    overrides = {"bots_domain": "bots.test"}

    def wait_running(self, client, pc_id):
        for _ in range(100):
            pc = client.get_pc(pc_id)
            if pc["status"] == "running":
                return pc
            time.sleep(0.05)
        self.fail(f"{pc_id} never started: {pc}")

    def via_host(self, host, path="/"):
        request = urllib.request.Request(self.url + path, headers={"Host": host})
        with urllib.request.urlopen(request) as response:
            return response.status, response.read()

    def test_pc_with_ai_bots(self):
        kim = self.user("kim@example.com")
        self.assertTrue(kim.me()["botsAvailable"])
        pc = kim.request("POST", "/v1/pcs", {"bots": True})
        self.assertEqual(
            (pc["status"], pc["cpu"], pc["memoryGiB"], pc["bots"]), ("creating", 2, 4, True)
        )
        pc = self.wait_running(kim, pc["id"])
        host = pc["botsUrl"].removeprefix("https://")
        self.assertTrue(host.endswith(".bots.test"))
        # The bot server got its own key for cloud computers.
        self.assertIn(
            f"AI bots {pc['id']}", [k["name"] for k in kim.request("GET", "/v1/keys")["keys"]]
        )
        link = kim.request("POST", f"/v1/pcs/{pc['id']}/bots")["url"]
        self.assertRegex(link, rf"^https://{re.escape(host)}/pair#code=[A-Z0-9-]+$")
        # Its subdomain reaches the PC, with the Host header kept.
        status, body = self.via_host(host, "/pair")
        self.assertEqual(status, 200)
        self.assertIn(host.encode(), body)
        # Caddy may get a certificate only for hosts Naav serves.
        allowed = urllib.request.urlopen(f"{self.url}/v1/tls/allowed?domain={host}")
        self.assertEqual(allowed.status, 200)
        with self.assertRaises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(f"{self.url}/v1/tls/allowed?domain=evil.bots.test")
        self.assertEqual(caught.exception.code, 404)
        # Someone else's subdomain guess finds nothing; a stopped PC serves nothing.
        with self.assertRaises(urllib.error.HTTPError) as caught:
            self.via_host("nope.bots.test")
        self.assertEqual(caught.exception.code, 404)
        kim.stop(pc["id"])
        self.assertFalse(self.service.bots_tunnels.active())
        with self.assertRaises(urllib.error.HTTPError) as caught:
            self.via_host(host)
        self.assertEqual(caught.exception.code, 404)
        self.assertEqual(
            self.code(lambda: kim.request("POST", f"/v1/pcs/{pc['id']}/bots")), "not_running"
        )
        kim.delete_pc(pc["id"])
        self.assertNotIn(
            f"AI bots {pc['id']}", [k["name"] for k in kim.request("GET", "/v1/keys")["keys"]]
        )

    def test_plain_pc_has_no_bots(self):
        lee = self.user("lee@example.com")
        pc = lee.create_pc()
        self.assertEqual(
            self.code(lambda: lee.request("POST", f"/v1/pcs/{pc['id']}/bots")), "not_bots"
        )


class BotsOnServer(Base):
    """Signing in opens the bot app at once: it runs on Naav's server, not in a PC."""

    overrides = {"bots_domain": "bots.test", "bots_hub": "server"}

    def open(self, client):
        for _ in range(100):
            hub = client.request("POST", "/v1/bots/open")
            if "link" in hub:
                return hub
            self.assertEqual(hub["status"], "starting")
            time.sleep(0.05)
        self.fail(f"the bot app never started: {hub}")

    def test_bot_app_opens_without_a_pc(self):
        ana = self.user("ana@example.com")
        self.assertTrue(ana.me()["botsOnServer"])
        self.assertEqual(ana.request("GET", "/v1/bots"), {"status": "none"})
        hub = self.open(ana)
        host = hub["url"].removeprefix("https://")
        self.assertTrue(host.endswith(".bots.test"))
        self.assertRegex(hub["link"], rf"^https://{re.escape(host)}/pair#code=[A-Z0-9-]+$")
        # No PC was made: the bots ask for one through the Boat API when they need it,
        # with the key made for the bot app.
        self.assertEqual(ana.request("GET", "/v1/pcs")["pcs"], [])
        keys = [k["name"] for k in ana.request("GET", "/v1/keys")["keys"]]
        self.assertEqual(keys.count("Naav bots"), 1)
        row = self.service.hub_row(ana.me()["id"])
        token = self.service.hubs.servers[row["id"]][1]["token"]
        self.assertEqual(self.service.hubs.servers[row["id"]][1]["boat_api"], self.url + "/api/v1")
        request = urllib.request.Request(
            self.url + "/api/v1/sandboxes", data=b"{}", method="POST",
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        )  # fmt: skip
        with urllib.request.urlopen(request) as response:
            self.assertIn(response.status, (201, 202))
        self.assertEqual(len(ana.request("GET", "/v1/pcs")["pcs"]), 1)
        # Its address reaches the bot app; Caddy may get a certificate for it.
        request = urllib.request.Request(self.url + "/", headers={"Host": host})
        with urllib.request.urlopen(request) as response:
            self.assertIn(b"Naav bots", response.read())
        self.assertEqual(
            urllib.request.urlopen(f"{self.url}/v1/tls/allowed?domain={host}").status, 200
        )
        # Opening again reuses it, and one that stopped answering is started again.
        self.assertEqual(self.open(ana)["url"], hub["url"])
        self.service.hubs.stop(row["id"])
        again = self.open(ana)
        self.assertEqual(again["url"], hub["url"])
        self.assertEqual(self.service.store.one("SELECT COUNT(*) AS n FROM hubs")["n"], 1)

    def test_people_get_their_own_bot_app(self):
        one, two = self.user("one@example.com"), self.user("two@example.com")
        a, b = self.open(one), self.open(two)
        self.assertNotEqual(a["url"], b["url"])
        ports = [r["port"] for r in self.service.store.all("SELECT port FROM hubs")]
        self.assertEqual(len(set(ports)), len(ports))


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


class Integrations(unittest.TestCase):
    """Request shapes for Dodo Payments, ZeptoMail and Whatomate, without the network."""

    def dodo(self):
        dodo = payments.Dodo(
            "dodo_test_key", "whsec_" + base64.b64encode(b"k" * 24).decode(), "pdt_1", "test"
        )
        dodo.calls = []

        def call(method, path, body=None):
            dodo.calls.append((method, path, body))
            if path == "/checkouts":
                return {
                    "session_id": "cks_1",
                    "checkout_url": "https://test.checkout.dodopayments.com/session/cks_1",
                }
            return dodo.answer

        dodo.call = call
        return dodo

    def test_dodo_checkout_and_confirm(self):
        dodo = self.dodo()
        order = dodo.create_order(
            1500,
            "USD",
            "rcpt_1",
            {"email": "a@b.co", "user_id": "u", "return_url": "https://n/app"},
        )
        self.assertEqual(order["id"], "rcpt_1")
        _, path, body = dodo.calls[0]
        self.assertEqual(path, "/checkouts")
        self.assertEqual(
            body["product_cart"], [{"product_id": "pdt_1", "quantity": 1, "amount": 1500}]
        )
        self.assertEqual(body["return_url"], "https://n/app?paid=rcpt_1")
        dodo.answer = {
            "status": "succeeded",
            "total_amount": 1500,
            "metadata": {"naav_order": "rcpt_1", "naav_amount": "1500"},
        }
        self.assertEqual(dodo.confirm("rcpt_1", {"paymentId": "pay_9"}), "pay_9")
        self.assertIsNone(dodo.confirm("rcpt_2", {"paymentId": "pay_9"}))  # someone else's payment
        dodo.answer = {**dodo.answer, "total_amount": 100}
        self.assertIsNone(dodo.confirm("rcpt_1", {"paymentId": "pay_9"}))  # paid less than asked
        dodo.answer = {**dodo.answer, "total_amount": 1500, "status": "processing"}
        self.assertIsNone(dodo.confirm("rcpt_1", {"paymentId": "pay_9"}))
        self.assertIsNone(dodo.confirm("rcpt_1", {"paymentId": "../x"}))

    def test_dodo_webhook_signature(self):
        dodo = self.dodo()
        raw = json.dumps({"type": "payment.succeeded", "data": {"payment_id": "pay_9", "total_amount": 1500,
                          "metadata": {"naav_order": "rcpt_1", "naav_amount": "1500"}}}).encode()  # fmt: skip
        stamp = str(int(time.time()))
        digest = hmac.new(b"k" * 24, f"msg_1.{stamp}.".encode() + raw, hashlib.sha256).digest()
        headers = {"webhook-id": "msg_1", "webhook-timestamp": stamp,
                   "webhook-signature": "v1,bad v1," + base64.b64encode(digest).decode()}  # fmt: skip
        self.assertEqual(dodo.webhook(raw, headers), [("rcpt_1", "pay_9")])
        with self.assertRaises(payments.ApiError):
            dodo.webhook(raw + b" ", headers)
        old = {**headers, "webhook-timestamp": str(int(stamp) - 3600)}
        with self.assertRaises(payments.ApiError):
            dodo.webhook(raw, old)

    def test_zeptomail_request(self):
        from .mail import Mailer

        mailer = Mailer({"zeptomail_token": "abc", "zeptomail_url": "https://api.zeptomail.in/v1.1/email",
                         "smtp_from": "Naav <no-reply@naavbot.com>", "smtp_host": ""})  # fmt: skip
        request = mailer.zeptomail_request("u@x.co", "Hi", "Body")
        self.assertEqual(request.get_header("Authorization"), "Zoho-enczapikey abc")
        body = json.loads(request.data)
        self.assertEqual(body["from"], {"address": "no-reply@naavbot.com", "name": "Naav"})
        self.assertEqual(body["to"], [{"email_address": {"address": "u@x.co"}}])
        self.assertEqual((body["subject"], body["textbody"]), ("Hi", "Body"))

    def test_whatomate_request(self):
        from .whatsapp import Alerts

        alerts = Alerts({"whatomate_url": "https://wa.example", "whatomate_key": "whm_x",
                         "whatomate_template": "naav_alert", "admin_whatsapp": "+91 98765-43210"})  # fmt: skip
        self.assertTrue(alerts.enabled)
        request = alerts.request("New signup: a@b.co")
        self.assertEqual(request.full_url, "https://wa.example/api/messages/template")
        self.assertEqual(request.get_header("X-api-key"), "whm_x")
        self.assertEqual(json.loads(request.data), {"phone_number": "919876543210", "template_name": "naav_alert",
                                                    "template_params": {"1": "New signup: a@b.co"}})  # fmt: skip
        self.assertFalse(Alerts({}).enabled)


class AdminCommand(Base):
    def test_ensure_admin(self):
        self.service.ensure_admin("Boss@Example.com", "long-password-1")
        boss = self.login("boss@example.com", "long-password-1")
        me = boss.me()
        self.assertTrue(me["admin"] and me["verified"])
        self.user("pat@example.com")
        self.service.ensure_admin("pat@example.com", "another-password")
        self.assertTrue(self.login("pat@example.com", "another-password").me()["admin"])


class Plans(Base):
    def test_plan_arithmetic(self):
        self.assertEqual(
            [plans.per_day(p["price"]) for p in plans.PLANS.values()], [0.5, 1.63, 3.3]
        )
        self.assertEqual(
            [round(p["hours"] / 30, 1) for p in plans.PLANS.values()], [3.3, 10.0, 26.7]
        )
        self.assertEqual(
            (plans.weight(1, 2), plans.weight(2, 4), plans.weight(4, 8), plans.weight(2, 8)),
            (0.5, 1, 2, 2),
        )
        self.assertEqual(plans.next_reset(1796826412), 1798761600)  # 2026-12-09 -> 2027-01-01 UTC
        self.assertEqual(plans.month(1798761600), "2027-01")

    def run_for(self, pc_id, seconds):
        row = self.service.store.one("SELECT * FROM pcs WHERE id = ?", pc_id)
        self.service.store.run(
            "UPDATE pcs SET metered_at = ? WHERE id = ?", row["metered_at"] - seconds, pc_id
        )
        self.service.meter()

    def test_plan_hours_then_extra_then_wallet(self):
        gita = self.user("gita@example.com")
        catalog = gita.billing()["plans"]
        self.assertEqual(
            [(p["id"], p["priceText"], p["perDayText"], p["hours"]) for p in catalog],
            [
                ("starter", "$15", "$0.50", 100),
                ("pro", "$49", "$1.63", 300),
                ("max", "$99", "$3.30", 800),
            ],
        )
        gita.request("POST", "/v1/billing/plan", {"plan": "pro"})  # fake payments: starts at once
        me = gita.me()
        self.assertEqual((me["plan"]["id"], me["plan"]["hoursLeft"]), ("pro", 300))
        self.assertEqual(
            (me["limits"]["maxCpu"], me["limits"]["maxMemoryGiB"], me["limits"]["maxPcs"]),
            (4, 8, 6),
        )
        self.assertEqual(
            self.code(lambda: gita.request("POST", "/v1/billing/plan", {"plan": "max"})), "has_plan"
        )
        pc = gita.create_pc(cpu=4, memory_gib=8, ttl=86400)  # counts two computer-hours an hour
        self.run_for(pc["id"], 3 * 3600)
        billing = gita.billing()
        self.assertAlmostEqual(billing["plan"]["usedHours"], 6, places=2)
        self.assertEqual(billing["balance"], 1)  # the plan paid, not the wallet
        # Past the allowance, each computer-hour costs the extra-hour price from the wallet.
        self.service.store.run(
            "UPDATE plan_usage SET used = ? WHERE user_id = ?", 299 * plans.MICRO, me["id"]
        )
        self.run_for(pc["id"], 3600)  # 2 computer-hours: 1 from the plan, 1 extra at $0.05
        billing = gita.billing()
        self.assertEqual(billing["plan"]["hoursLeft"], 0)
        self.assertAlmostEqual(billing["balance"], 0.95, places=3)
        self.assertAlmostEqual(billing["burnPerHour"], 0.10)  # 2 computer-hours at $0.05
        # With hours left, an empty wallet does not stop the PC; without, it does.
        self.service.store.run("UPDATE users SET balance = 0 WHERE id = ?", me["id"])
        self.service.store.run("UPDATE plan_usage SET used = 0 WHERE user_id = ?", me["id"])
        self.service.meter()
        self.assertEqual(gita.list_pcs()[0]["status"], "running")
        self.service.store.run(
            "UPDATE plan_usage SET used = ? WHERE user_id = ?", 300 * plans.MICRO, me["id"]
        )
        self.service.meter()
        self.assertEqual(gita.list_pcs()[0]["status"], "stopped")

    def test_admin_grants_and_ends_a_plan(self):
        root = self.login("root@example.com")
        hari = self.user("hari@example.com")
        hid = hari.me()["id"]
        row = root.request("POST", f"/v1/admin/users/{hid}", {"plan": "max", "planDays": 10})
        self.assertEqual(row["plan"], "max")
        self.assertEqual(hari.me()["plan"]["name"], "Max")
        self.assertFalse(hari.me()["plan"]["renews"])
        self.assertEqual(
            self.code(lambda: root.request("POST", f"/v1/admin/users/{hid}", {"plan": "gold"})),
            "bad_request",
        )
        root.request("POST", f"/v1/admin/users/{hid}", {"plan": ""})
        self.assertIsNone(hari.me()["plan"])

    def test_dodo_subscription_events(self):
        secret = base64.b64encode(b"k" * 24).decode()
        dodo = payments.Dodo(
            "key",
            "whsec_" + secret,
            "pdt_1",
            "test",
            {"starter": "pdt_s", "pro": "pdt_p", "max": ""},
        )
        self.assertEqual(dodo.plans(), ["starter", "pro"])
        sent = []
        dodo.call = lambda method, path, body=None: (
            sent.append((method, path, body)) or {"checkout_url": "https://pay/x"}
        )
        started = dodo.create_subscription(
            "pro", {"email": "a@b.co", "user_id": "usr_1", "return_url": "https://n/app"}
        )
        self.assertEqual(started, {"checkoutUrl": "https://pay/x"})
        body = sent[0][2]
        self.assertEqual(body["product_cart"], [{"product_id": "pdt_p", "quantity": 1}])
        self.assertEqual(body["metadata"], {"naav_user": "usr_1", "naav_plan": "pro"})
        with self.assertRaises(payments.ApiError):
            dodo.create_subscription("max", {"email": "a@b.co", "user_id": "u", "return_url": "x"})
        sub = {"subscription_id": "sub_1", "product_id": "pdt_s", "status": "active",
               "next_billing_date": "2027-01-09T10:00:00Z", "metadata": {"naav_user": "usr_1", "naav_plan": "max"}}  # fmt: skip
        state = dodo.plan_state(sub)
        self.assertEqual(state["plan"], "starter")  # the product bought decides, not metadata
        self.assertEqual(state["until"], 1799488800 + dodo.GRACE)
        self.assertEqual(dodo.plan_state({**sub, "status": "expired"})["until"], 0)
        self.assertEqual(dodo.plan_state({**sub, "status": "cancelled"})["until"], 1799488800)
        self.assertIsNone(dodo.plan_state({**sub, "product_id": "pdt_other"}))
        raw = json.dumps({"type": "subscription.renewed", "data": sub}).encode()
        stamp = str(int(time.time()))
        digest = hmac.new(b"k" * 24, f"m.{stamp}.".encode() + raw, hashlib.sha256).digest()
        headers = {
            "webhook-id": "m",
            "webhook-timestamp": stamp,
            "webhook-signature": "v1," + base64.b64encode(digest).decode(),
        }
        self.assertEqual(dodo.webhook(raw, headers), [state])


class FakeBoat:
    """A small boat.dev for tests: sandboxes, commands, files and desktops."""

    def __init__(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        self.boxes, self.files, self.calls, self.processes = {}, {}, [], {}
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def send(self, status, body, raw=False):
                data = body if raw else json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def handle_any(self, method):
                from urllib.parse import parse_qs, urlparse

                url = urlparse(self.path)
                query = {k: v[0] for k, v in parse_qs(url.query).items()}
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length) or b"{}") if length else {}
                if self.headers.get("Authorization") != "Bearer boat_test":
                    return self.send(
                        401, {"ok": False, "error": {"code": "unauthorized", "message": "bad key"}}
                    )
                parts = url.path.removeprefix("/api/v1/").split("/")
                fake.calls.append((method, "/".join(parts), body))
                box = fake.boxes.get(parts[1]) if len(parts) > 1 else None
                if parts == ["sandboxes"] and method == "POST":
                    sid = "bx_" + "".join(
                        __import__("random").choice("23456789abcdefgh") for _ in range(8)
                    )
                    fake.boxes[sid] = {
                        "id": sid,
                        "name": body.get("name", ""),
                        "state": "ready",
                        "type": body["type"],
                        "labels": body.get("labels", {}),
                        "ttl": body["ttlSeconds"],
                    }
                    return self.send(
                        202, {"ok": True, "sandbox": {"id": sid, "state": "provisioning"}}
                    )
                if parts == ["sandboxes"]:
                    boxes = [b for b in fake.boxes.values() if b["labels"].get("naav") == "1"]
                    return self.send(
                        200, {"ok": True, "sandboxes": boxes, "pageInfo": {"hasMore": False}}
                    )
                if box is None:
                    return self.send(
                        404, {"ok": False, "error": {"code": "not_found", "message": "no sandbox"}}
                    )
                rest = parts[2:]
                if not rest and method == "GET":
                    return self.send(200, {"ok": True, "sandbox": box})
                if not rest and method == "PATCH":
                    box["ttl"] = body.get("ttlSeconds", box["ttl"])
                    return self.send(200, {"ok": True})
                if not rest and method == "DELETE":
                    assert self.headers.get("X-Ascii-Confirm-Delete") == box["id"]
                    del fake.boxes[box["id"]]
                    return self.send(202, {"ok": True})
                if rest == ["stop"]:
                    box["state"] = "archived"
                    return self.send(200, {"ok": True})
                if rest == ["resume"]:
                    box["state"] = "ready"
                    return self.send(200, {"ok": True})
                if rest == ["usage"]:
                    return self.send(200, {"ok": True, "cpuSeconds": 12})
                if rest == ["desktop"]:
                    return self.send(
                        200,
                        {"ok": True, "desktopUrl": f"https://desk.example/{box['id']}?t=secret"},
                    )
                if box["state"] != "ready":
                    return self.send(
                        409,
                        {"ok": False, "error": {"code": "sandbox_not_ready", "message": "stopped"}},
                    )
                if rest == ["commands"] and body.get("detached"):
                    pid = len(fake.processes) + 1
                    fake.processes[pid] = body["command"]
                    return self.send(200, {"ok": True, "processId": pid})
                if rest == ["commands"]:
                    return self.send(
                        200,
                        {
                            "ok": True,
                            "exitCode": 0,
                            "stdout": "boat: " + body["command"],
                            "stderr": "",
                        },
                    )
                if rest[:1] == ["commands"]:
                    return self.send(
                        200,
                        {
                            "running": False,
                            "exitCode": 0,
                            "stdout": fake.processes[int(rest[1])],
                            "stderr": "",
                        },
                    )
                if rest == ["files"] and method == "PUT":
                    fake.files[body["path"]] = base64.b64decode(body["content"])
                    return self.send(200, {"ok": True, "path": body["path"]})
                if rest == ["artifacts"]:
                    if query["path"] not in fake.files:
                        return self.send(
                            404, {"ok": False, "error": {"code": "not_found", "message": "missing"}}
                        )
                    return self.send(200, fake.files[query["path"]], raw=True)
                return self.send(
                    404, {"ok": False, "error": {"code": "not_found", "message": "route"}}
                )

            def do_GET(self):
                self.handle_any("GET")

            def do_POST(self):
                self.handle_any("POST")

            def do_PUT(self):
                self.handle_any("PUT")

            def do_PATCH(self):
                self.handle_any("PATCH")

            def do_DELETE(self):
                self.handle_any("DELETE")

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.api = f"http://127.0.0.1:{self.httpd.server_address[1]}/api/v1"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class BoatCloud(Base):
    """PCs on boat.dev when Naav's own servers are full, chosen by the admin."""

    @classmethod
    def setUpClass(cls):
        cls.boat = FakeBoat()
        cls.overrides = {"boat_key": "boat_test", "boat_api": cls.boat.api, "max_pcs": 5}
        super().setUpClass()

    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        cls.boat.close()

    def admin(self):
        return self.login("root@example.com")

    def place(self, **body):
        return self.admin().request("POST", "/v1/admin/placement", body)

    def test_admin_chooses_boat_and_the_pc_works(self):
        self.assertEqual(self.admin().request("GET", "/v1/admin/placement")["mode"], "auto")
        self.assertEqual(self.place(mode="boat")["mode"], "boat")
        alice = self.user("cloud-alice@example.com")
        pc = alice.create_pc(cpu=2, memory_gib=4, ttl=600)
        self.assertEqual(pc["status"], "running")
        row = self.service.store.one("SELECT handle FROM pcs WHERE id = ?", pc["id"])
        self.assertTrue(row["handle"].startswith("boat:bx_"))
        box = self.boat.boxes[row["handle"][5:]]
        self.assertEqual((box["type"], box["labels"]["naav"]), ("small", "1"))
        self.assertNotIn("boat", json.dumps(alice.get_pc(pc["id"])))  # people see a Naav PC
        self.assertIn("boat: bash -lc 'echo hi'", alice.run(pc["id"], "echo hi")["stdout"])
        job = alice.run(pc["id"], ["sleep", "5"], detach=True)["job"]
        self.assertIn("sleep 5", alice.job_logs(pc["id"], job))
        alice.upload(pc["id"], "/workspace/a.txt", b"hello")
        self.assertEqual(alice.download(pc["id"], "/workspace/a.txt"), b"hello")
        link = alice.request("POST", f"/v1/pcs/{pc['id']}/desktop")["url"]
        self.assertTrue(link.startswith("https://desk.example/"))
        self.assertEqual(alice.stop(pc["id"])["status"], "stopped")
        self.assertEqual(box["state"], "archived")
        self.assertEqual(alice.resume(pc["id"], ttl=600)["status"], "running")
        self.service.reconcile()  # boat.dev PCs are not forgotten
        self.assertEqual(alice.get_pc(pc["id"])["status"], "running")
        pcs = self.admin().request("GET", "/v1/admin/pcs")["pcs"]
        self.assertEqual([p["where"] for p in pcs if p["id"] == pc["id"]], ["boat.dev"])
        alice.delete_pc(pc["id"])
        self.assertNotIn(box["id"], self.boat.boxes)

    def test_auto_fills_naav_first_then_boat(self):
        self.place(mode="auto", localLimit=1)
        bob = self.user("cloud-bob@example.com")
        first, second = bob.create_pc(), bob.create_pc()
        handles = [
            self.service.store.one("SELECT handle FROM pcs WHERE id = ?", p["id"])["handle"]
            for p in (first, second)
        ]
        self.assertFalse(handles[0].startswith("boat:"))
        self.assertTrue(handles[1].startswith("boat:"))
        self.place(mode="local", localLimit=0)
        third = bob.create_pc()
        handle = self.service.store.one("SELECT handle FROM pcs WHERE id = ?", third["id"])[
            "handle"
        ]
        self.assertFalse(handle.startswith("boat:"))
        for pc in (first, second, third):
            bob.delete_pc(pc["id"])
        self.place(mode="auto")

    def test_only_admins_choose(self):
        carol = self.user("cloud-carol@example.com")
        self.assertEqual(
            self.code(lambda: carol.request("POST", "/v1/admin/placement", {"mode": "boat"})),
            "forbidden",
        )
        self.assertEqual(self.code(lambda: self.place(mode="moon")), "bad_request")


class NoBoat(Base):
    def test_boat_needs_a_key(self):
        admin = self.login("root@example.com")
        view = admin.request("GET", "/v1/admin/placement")
        self.assertFalse(view["boatReady"])
        self.assertEqual(
            self.code(lambda: admin.request("POST", "/v1/admin/placement", {"mode": "boat"})),
            "boat_off",
        )


class BoatKeyInDashboard(Base):
    """An admin pastes the boat.dev key in the dashboard instead of the server's settings."""

    @classmethod
    def setUpClass(cls):
        cls.boat = FakeBoat()
        cls.overrides = {"boat_key": "", "boat_api": cls.boat.api}
        super().setUpClass()

    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        cls.boat.close()

    def test_admin_adds_checks_and_removes_the_key(self):
        admin = self.login("root@example.com")
        place = lambda body: admin.request("POST", "/v1/admin/placement", body)  # noqa: E731
        self.assertEqual(self.code(lambda: place({"boatKey": "boat_wrong"})), "bad_key")
        self.assertFalse(admin.request("GET", "/v1/admin/placement")["boatReady"])
        view = place({"boatKey": " boat_test ", "mode": "boat"})
        self.assertEqual(
            (view["boatReady"], view["boatKey"], view["mode"]), (True, "…test", "boat")
        )
        self.assertNotIn("boat_test", json.dumps(view))
        self.assertNotIn("boat_test", json.dumps(admin.request("GET", "/v1/admin/audit")))
        pc = self.user("key-alice@example.com").create_pc()
        handle = self.service.store.one("SELECT handle FROM pcs WHERE id = ?", pc["id"])["handle"]
        self.assertTrue(handle.startswith("boat:"))
        view = place({"boatKey": ""})
        self.assertEqual((view["boatReady"], view["mode"]), (False, "local"))
        pc = self.user("key-bob@example.com").create_pc()
        handle = self.service.store.one("SELECT handle FROM pcs WHERE id = ?", pc["id"])["handle"]
        self.assertFalse(handle.startswith("boat:"))


class OtherServer(Base):
    """A second Naav server gives PCs through its /api/v1, with a key an admin adds here."""

    overrides = {"bots_domain": "bots.test"}

    @classmethod
    def setUpClass(cls):
        cls.remote_tmp = tempfile.TemporaryDirectory()
        config = {**settings.load(), "backend": "mock", "payments": "fake", "max_pcs": 5,
                  "db": os.path.join(cls.remote_tmp.name, "r.db"), "rate_per_minute": 0,
                  "login_per_minute": 0, "require_verify": False, "port": 0}  # fmt: skip
        cls.remote = server.build(config)
        cls.remote_httpd = server.serve(cls.remote)
        cls.remote_url = f"http://127.0.0.1:{cls.remote_httpd.server_address[1]}"
        cls.remote.config["public_url"] = cls.remote_url
        threading.Thread(target=cls.remote_httpd.serve_forever, daemon=True).start()
        owner = Naav(cls.remote_url)
        owner.signup("naav@example.com", "correct-horse")  # admin of the second server
        me = owner.me()
        owner.request("POST", f"/v1/admin/users/{me['id']}", {"credit": 100})
        cls.remote_key = owner.api_key
        super().setUpClass()

    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        cls.remote_httpd.shutdown()
        cls.remote_httpd.server_close()
        cls.remote.store.close_thread()
        cls.remote_tmp.cleanup()

    def test_admin_adds_a_server_and_its_pcs_work(self):
        admin = self.login("root@example.com")
        add = lambda key: admin.request(  # noqa: E731
            "POST", "/v1/admin/servers", {"name": "Pune", "url": self.remote_url, "apiKey": key}
        )
        self.assertEqual(self.code(lambda: add("nv_live_wrong")), "bad_key")
        view = add(self.remote_key)
        server_id = view["servers"][0]["id"]
        self.assertNotIn(self.remote_key, json.dumps(view))
        self.assertEqual(view["servers"][0]["url"], self.remote_url + "/api/v1")
        admin.request("POST", "/v1/admin/placement", {"mode": server_id})
        alice = self.user("srv-alice@example.com")
        pc = alice.create_pc(cpu=2, memory_gib=4, ttl=600)
        self.assertEqual(pc["status"], "running")
        handle = self.service.store.one("SELECT handle FROM pcs WHERE id = ?", pc["id"])["handle"]
        self.assertTrue(handle.startswith(server_id + ":bx_"))
        far = self.remote.store.one("SELECT * FROM pcs WHERE boat_id = ?", handle.split(":")[1])
        self.assertEqual(json.loads(far["boat_labels"])["naav"], "1")
        self.assertEqual(alice.run(pc["id"], "echo hi")["exitCode"], 0)
        alice.upload(pc["id"], "/workspace/a.txt", b"hello")
        self.assertEqual(alice.download(pc["id"], "/workspace/a.txt"), b"hello")
        self.assertIn(
            self.remote_url + "/d/", alice.request("POST", f"/v1/pcs/{pc['id']}/desktop")["url"]
        )
        self.assertEqual(alice.stop(pc["id"])["status"], "stopped")
        self.assertEqual(alice.resume(pc["id"], ttl=600)["status"], "running")
        self.service.reconcile()
        self.assertEqual(alice.get_pc(pc["id"])["status"], "running")
        pcs = admin.request("GET", "/v1/admin/pcs")["pcs"]
        self.assertEqual([p["where"] for p in pcs if p["id"] == pc["id"]], ["Pune"])
        self.assertEqual(
            self.code(lambda: admin.request("DELETE", f"/v1/admin/servers/{server_id}")),
            "server_busy",
        )
        alice.delete_pc(pc["id"])
        self.assertEqual(
            self.remote.store.one("SELECT status FROM pcs WHERE id = ?", far["id"])["status"],
            "deleted",
        )
        view = admin.request("DELETE", f"/v1/admin/servers/{server_id}")
        self.assertEqual((view["servers"], view["mode"]), ([], "auto"))

    def test_ai_bots_pc_on_another_server(self):
        admin = self.login("root@example.com")
        server_id = admin.request(
            "POST",
            "/v1/admin/servers",
            {"name": "Pune", "url": self.remote_url, "apiKey": self.remote_key},
        )["servers"][0]["id"]
        admin.request("POST", "/v1/admin/placement", {"mode": server_id})
        try:
            bea = self.user("srv-bea@example.com")
            pc = bea.request("POST", "/v1/pcs", {"bots": True})
            for _ in range(200):
                pc = bea.get_pc(pc["id"])
                if pc["status"] != "creating":
                    break
                time.sleep(0.05)
            self.assertEqual(pc["status"], "running")
            handle = self.service.store.one("SELECT handle FROM pcs WHERE id = ?", pc["id"])[
                "handle"
            ]
            self.assertTrue(handle.startswith(server_id + ":bx_"))
            link = bea.request("POST", f"/v1/pcs/{pc['id']}/bots")["url"]
            host = pc["botsUrl"].removeprefix("https://")
            self.assertRegex(link, rf"^https://{re.escape(host)}/pair#code=[A-Z0-9-]+$")
            # The bots address here reaches the PC's web app over there, with its own Host.
            request = urllib.request.Request(self.url + "/pair", headers={"Host": host})
            with urllib.request.urlopen(request) as response:
                self.assertIn(host.encode(), response.read())
            # The relay there takes only its owner's key and a real host name.
            bx = handle.split(":")[1]
            for headers in (
                {"X-Naav-Host": host},
                {"Authorization": f"Bearer {self.remote_key}", "X-Naav-Host": "a b"},
            ):
                request = urllib.request.Request(
                    f"{self.remote_url}/api/v1/sandboxes/{bx}/web/", headers=headers
                )
                with self.assertRaises(urllib.error.HTTPError):
                    urllib.request.urlopen(request)
            # Stopped and started again, the same PC comes back with its bots.
            self.assertEqual(bea.stop(pc["id"])["status"], "stopped")
            bea.resume(pc["id"], ttl=600)
            for _ in range(200):
                if bea.get_pc(pc["id"])["status"] == "running":
                    break
                time.sleep(0.05)
            self.assertEqual(bea.get_pc(pc["id"])["status"], "running")
            self.assertEqual(
                self.service.store.one("SELECT handle FROM pcs WHERE id = ?", pc["id"])["handle"],
                handle,
            )
            self.assertIn("pair#code=", bea.request("POST", f"/v1/pcs/{pc['id']}/bots")["url"])
            bea.delete_pc(pc["id"])
        finally:
            admin.request("POST", "/v1/admin/placement", {"mode": "auto"})
            for row in self.service.store.all("SELECT id FROM servers"):
                admin.request("DELETE", f"/v1/admin/servers/{row['id']}")
