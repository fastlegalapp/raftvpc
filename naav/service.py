"""Naav business logic: accounts, keys, PCs, billing, admin."""

import hashlib
import hmac
import json
import os
import re
import secrets
import sys
import tempfile
import threading
import time
from pathlib import Path

from .cloud import Remotes, api_base, boat_key, placement, remote_id
from .config import MICRO, money, symbol
from .desktop import Desktops
from .errors import ApiError
from .plans import PLANS, month, next_reset, per_day, weight
from .guest import BOTS_PORT, Guest
from . import hubs
from .hubs import free
from .whatsapp import Alerts

PBKDF2_ROUNDS = 310_000
EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
MIN_RUNTIME = 600  # a PC may start only if the balance covers this many seconds
SETUP_DEADLINE = 1800  # an agent PC still setting up after this long has failed
BOAT_ALPHABET = "23456789abcdefghjkmnpqrstuvwxyz"


def now():
    return int(time.time())


def new_id(prefix):
    return f"{prefix}_{secrets.token_hex(8)}"


def hash_password(password):
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, PBKDF2_ROUNDS)
    return f"pbkdf2${PBKDF2_ROUNDS}${salt.hex()}${digest.hex()}"


def check_password(password, stored):
    try:
        _, rounds, salt, digest = stored.split("$")
        candidate = hashlib.pbkdf2_hmac(
            "sha256", password.encode(), bytes.fromhex(salt), int(rounds)
        )
        return hmac.compare_digest(candidate.hex(), digest)
    except ValueError:
        return False


def token_hash(token):
    # Tokens are 256-bit random values, so a fast hash is enough to store them.
    return hashlib.sha256(token.encode()).hexdigest()


class RateLimiter:
    def __init__(self, per_minute):
        self.per_minute = per_minute
        self.buckets = {}
        self.lock = threading.Lock()

    def allow(self, key):
        if self.per_minute <= 0:
            return True
        with self.lock:
            tokens, last = self.buckets.get(key, (self.per_minute, time.monotonic()))
            current = time.monotonic()
            tokens = min(self.per_minute, tokens + (current - last) * self.per_minute / 60)
            allowed = tokens >= 1
            self.buckets[key] = (tokens - 1 if allowed else tokens, current)
            return allowed


class Service:
    def __init__(self, store, backend, config, mailer, payments, desktops):
        self.store = store
        self.backend = backend
        self.config = config
        self.mailer = mailer
        self.payments = payments
        self.desktops = desktops
        self.limiter = RateLimiter(config["rate_per_minute"])
        self.login_limiter = RateLimiter(config["login_per_minute"])
        self.create_lock = threading.Lock()
        self.guest = Guest(backend)
        self.alerts = Alerts(config)
        # Tunnels to each AI bots PC's web edge, opened on first use.
        self.bots_tunnels = Desktops(
            backend, config, start=lambda handle, port: backend.forward(handle, BOTS_PORT, port)
        )
        self.provisioning = set()  # pc ids with a setup thread running
        # Each person's bot app on this server (hubs.py), and the ones being started now.
        self.hubs = hubs.build(config)
        self.hub_lock = threading.Lock()
        self.hub_starting = set()

    def fmt(self, micro):
        return money(micro, self.config["currency"])

    # ------------------------------------------------------------ accounts

    def check_login_rate(self, client):
        if not self.login_limiter.allow(client):
            raise ApiError(429, "rate_limited", "too many attempts; wait a minute")

    def signup(self, body, client="?"):
        self.check_login_rate(client)
        if not self.config["signup_open"]:
            raise ApiError(403, "signup_closed", "signup is closed on this server")
        email = str(body.get("email", "")).strip().lower()
        password = str(body.get("password", ""))
        if not EMAIL.match(email) or len(email) > 254:
            raise ApiError(400, "bad_email", "a valid email is required")
        if len(password) < 8:
            raise ApiError(400, "weak_password", "password must have at least 8 characters")
        user_id = new_id("usr")
        bonus = self.config["signup_credit"] if self.config["billing"] else 0
        with self.store.tx():
            if self.store.one("SELECT 1 FROM users WHERE email = ?", email):
                raise ApiError(409, "email_taken", "an account with this email exists")
            first = self.store.one("SELECT COUNT(*) AS n FROM users")["n"] == 0
            self.store.run(
                "INSERT INTO users (id, email, password, is_admin, verified, balance, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                user_id, email, hash_password(password), int(first),
                int(first or not self.config["require_verify"]), bonus, now(),
            )  # fmt: skip
            if bonus:
                self.ledger(user_id, bonus, "signup_bonus", None)
        self.store.audit(user_id, "signup")
        self.alerts.admin(f"New signup: {email}")
        self.send_verification(user_id, email)
        key = self.issue_key(user_id, "default", "api")
        return {"user": self.user_view(user_id), "apiKey": key}

    def ensure_admin(self, email, password):
        """Create a confirmed admin account, or make an existing one admin with this password."""
        email = email.strip().lower()
        if not EMAIL.match(email):
            raise ApiError(400, "bad_email", "a valid email is required")
        if len(password) < 8:
            raise ApiError(400, "weak_password", "password must have at least 8 characters")
        existing = self.store.one("SELECT id FROM users WHERE email = ?", email)
        if existing:
            self.store.run(
                "UPDATE users SET is_admin = 1, verified = 1, disabled = 0, password = ? WHERE id = ?",
                hash_password(password), existing["id"],
            )  # fmt: skip
            self.store.run(
                "DELETE FROM api_keys WHERE user_id = ? AND kind = 'session'", existing["id"]
            )
            self.store.audit(existing["id"], "admin.promote")
            return existing["id"]
        user_id = new_id("usr")
        self.store.run(
            "INSERT INTO users (id, email, password, is_admin, verified, balance, created_at) "
            "VALUES (?, ?, ?, 1, 1, 0, ?)",
            user_id, email, hash_password(password), now(),
        )  # fmt: skip
        self.issue_key(user_id, "default", "api")
        self.store.audit(user_id, "admin.create")
        return user_id

    def login(self, body, client="?"):
        self.check_login_rate(client)
        email = str(body.get("email", "")).strip().lower()
        user = self.store.one("SELECT * FROM users WHERE email = ?", email)
        if not user or not check_password(str(body.get("password", "")), user["password"]):
            raise ApiError(401, "bad_login", "wrong email or password")
        if user["disabled"]:
            raise ApiError(403, "disabled", "this account is disabled")
        self.store.audit(user["id"], "login")
        token = self.issue_key(user["id"], "dashboard", "session", ttl=7 * 86400)
        return {"user": self.user_view(user["id"]), "token": token}

    def logout(self, user):
        self.store.run("DELETE FROM api_keys WHERE id = ? AND kind = 'session'", user["key_id"])
        return {"loggedOut": True}

    def email_token(self, user_id, kind, ttl):
        token = secrets.token_urlsafe(32)
        self.store.run(
            "INSERT INTO email_tokens VALUES (?, ?, ?, ?, 0)",
            token_hash(token),
            user_id,
            kind,
            now() + ttl,
        )
        return token

    def use_email_token(self, token, kind):
        with self.store.tx():
            row = self.store.one(
                "SELECT * FROM email_tokens WHERE hash = ? AND kind = ?",
                token_hash(str(token)),
                kind,
            )
            if not row or row["used"] or row["expires_at"] < now():
                raise ApiError(400, "bad_token", "this link is invalid or has expired")
            self.store.run("UPDATE email_tokens SET used = 1 WHERE hash = ?", row["hash"])
        return row["user_id"]

    def send_verification(self, user_id, email):
        user = self.store.one("SELECT verified FROM users WHERE id = ?", user_id)
        if user["verified"]:
            return
        token = self.email_token(user_id, "verify", 3 * 86400)
        link = f"{self.config['public_url']}/app?verify={token}"
        self.mailer.send(
            email,
            "Confirm your Naav email",
            f"Welcome to Naav.\n\nConfirm your email to start creating PCs:\n{link}\n\n"
            "The link works for 3 days. If you did not sign up, ignore this email.",
        )

    def resend_verification(self, user):
        if user["verified"]:
            return {"verified": True}
        self.send_verification(user["id"], user["email"])
        return {"sent": True}

    def verify(self, body):
        user_id = self.use_email_token(body.get("token", ""), "verify")
        self.store.run("UPDATE users SET verified = 1 WHERE id = ?", user_id)
        self.store.audit(user_id, "email.verify")
        return {"verified": True}

    def forgot(self, body, client="?"):
        self.check_login_rate(client)
        email = str(body.get("email", "")).strip().lower()
        user = self.store.one("SELECT * FROM users WHERE email = ?", email)
        if user and not user["disabled"]:
            token = self.email_token(user["id"], "reset", 3600)
            link = f"{self.config['public_url']}/app?reset={token}"
            self.mailer.send(
                email,
                "Reset your Naav password",
                f"Someone asked to reset your Naav password.\n\nChoose a new one here:\n{link}\n\n"
                "The link works for one hour. If it was not you, ignore this email.",
            )
            self.store.audit(user["id"], "password.forgot")
        # Same answer either way, so the endpoint does not reveal who has an account.
        return {"sent": True}

    def reset(self, body):
        password = str(body.get("password", ""))
        if len(password) < 8:
            raise ApiError(400, "weak_password", "password must have at least 8 characters")
        user_id = self.use_email_token(body.get("token", ""), "reset")
        self.store.run(
            "UPDATE users SET password = ?, verified = 1 WHERE id = ?",
            hash_password(password),
            user_id,
        )
        # A reset may follow a stolen password: sign every browser out.
        self.store.run("DELETE FROM api_keys WHERE user_id = ? AND kind = 'session'", user_id)
        self.store.audit(user_id, "password.reset")
        return {"reset": True}

    def change_password(self, user, body):
        if not check_password(str(body.get("current", "")), user["password"]):
            raise ApiError(403, "bad_login", "current password is wrong")
        password = str(body.get("password", ""))
        if len(password) < 8:
            raise ApiError(400, "weak_password", "password must have at least 8 characters")
        self.store.run(
            "UPDATE users SET password = ? WHERE id = ?", hash_password(password), user["id"]
        )
        self.store.run(
            "DELETE FROM api_keys WHERE user_id = ? AND kind = 'session' AND id != ?",
            user["id"],
            user["key_id"],
        )
        self.store.audit(user["id"], "password.change")
        return {"changed": True}

    def issue_key(self, user_id, name, kind, ttl=None):
        prefix = "nv_live_" if kind == "api" else "nv_sess_"
        token = prefix + secrets.token_urlsafe(32)
        self.store.run(
            "INSERT INTO api_keys VALUES (?, ?, ?, ?, ?, ?, ?, NULL, ?)",
            new_id("key"), user_id, name[:64], token[:14], token_hash(token), kind,
            now() + ttl if ttl else None, now(),
        )  # fmt: skip
        return token

    def authenticate(self, header):
        if not header or not header.startswith("Bearer "):
            raise ApiError(401, "unauthorized", "send Authorization: Bearer <api key>")
        key = self.store.one(
            "SELECT * FROM api_keys WHERE hash = ?", token_hash(header[7:].strip())
        )
        if not key or (key["expires_at"] and key["expires_at"] < now()):
            raise ApiError(401, "unauthorized", "invalid or expired key")
        user = self.store.one("SELECT * FROM users WHERE id = ?", key["user_id"])
        if user["disabled"]:
            raise ApiError(403, "disabled", "this account is disabled")
        if not self.limiter.allow(key["user_id"]):
            raise ApiError(429, "rate_limited", "too many requests; slow down")
        self.store.run("UPDATE api_keys SET last_used_at = ? WHERE id = ?", now(), key["id"])
        user["key_id"] = key["id"]
        user["key_kind"] = key["kind"]
        return user

    def user_view(self, user_id):
        user = self.store.one("SELECT * FROM users WHERE id = ?", user_id)
        return {
            "id": user["id"],
            "email": user["email"],
            "admin": bool(user["is_admin"]),
            "verified": bool(user["verified"]),
            "disabled": bool(user["disabled"]),
            "createdAt": user["created_at"],
            "balance": user["balance"] / MICRO,
            "balanceText": self.fmt(user["balance"]),
            "limits": self.limits(user),
            "verificationRequired": self.config["require_verify"],
            "billing": self.config["billing"],
            "symbol": symbol(self.config["currency"]),
            "botsAvailable": bool(self.config["bots_domain"]),
            "botsOnServer": self.hub_mode(),
            "plan": self.plan_view(user),
        }

    def limits(self, user):
        plan = self.plan_of(user) or {}
        return {
            "maxPcs": max(user.get("max_pcs") or self.config["max_pcs"], plan.get("maxPcs", 0)),
            "maxCpu": max(self.config["max_cpu"], plan.get("maxCpu", 0)),
            "maxMemoryGiB": max(self.config["max_memory_gib"], plan.get("maxMemoryGiB", 0)),
            "maxTtl": self.config["max_ttl"],
        }

    # ------------------------------------------------------------ plans

    def plan_of(self, user, at=None):
        """The user's monthly plan while it is paid for, else None."""
        plan = PLANS.get(user.get("plan") or "")
        if plan and (user.get("plan_until") or 0) > (at or now()):
            return {**plan, "id": user["plan"]}
        return None

    def plan_used(self, user_id, at=None):
        """Computer-hours of this month's allowance used, in millionths."""
        row = self.store.one(
            "SELECT used FROM plan_usage WHERE user_id = ? AND month = ?", user_id, month(at)
        )
        return row["used"] if row else 0

    def plan_left(self, user, at=None):
        plan = self.plan_of(user, at)
        return max(0, plan["hours"] * MICRO - self.plan_used(user["id"], at)) if plan else 0

    def plan_view(self, user):
        plan = self.plan_of(user)
        if not plan:
            return None
        used = self.plan_used(user["id"])
        return {
            "id": plan["id"], "name": plan["name"], "price": plan["price"], "hours": plan["hours"],
            "usedHours": round(used / MICRO, 2), "hoursLeft": round(max(0, plan["hours"] * MICRO - used) / MICRO, 2),
            "until": user["plan_until"], "resetsAt": next_reset(),
            "renews": bool(user.get("plan_sub")) and not str(user.get("plan_sub")).startswith("admin"),
        }  # fmt: skip

    def plan_catalog(self):
        sellable = set(self.payments.plans())
        extra = self.config["extra_hour"]
        return [
            {"id": pid, **plan, "perDay": per_day(plan["price"]), "perDayText": self.fmt(per_day(plan["price"]) * MICRO),
             "priceText": f"{symbol(self.config['currency'])}{plan['price']:g}", "hoursPerDay": round(plan["hours"] / 30, 1),
             "extraHourText": self.fmt(extra), "available": pid in sellable}
            for pid, plan in PLANS.items()
        ]  # fmt: skip

    def set_plan(self, user_id, plan, until, sub, actor):
        """Record a plan state: from the payment provider, or from an admin."""
        if plan and plan not in PLANS:
            raise ApiError(400, "bad_request", f"plan must be one of: {', '.join(PLANS)}")
        user = self.store.one("SELECT * FROM users WHERE id = ?", user_id)
        if not user:
            return None
        if sub != "admin" and user["plan_sub"] and user["plan_sub"] != sub and until == 0:
            return user  # an old subscription ending does not end a newer one
        self.store.run(
            "UPDATE users SET plan = ?, plan_until = ?, plan_sub = ? WHERE id = ?",
            plan if until else "", until, sub, user_id,
        )  # fmt: skip
        self.store.audit(actor, "billing.plan", {"user": user_id, "plan": plan, "until": until})
        if until and (user["plan"] != plan or (user["plan_until"] or 0) < now()):
            self.alerts.admin(f"New plan: {PLANS[plan]['name']} for {user['email']}")
        return self.store.one("SELECT * FROM users WHERE id = ?", user_id)

    def apply_plan_state(self, state):
        if state:
            self.set_plan(state["user"], state["plan"], state["until"], state["sub"], state["user"])

    def subscribe(self, user, body):
        plan = str(body.get("plan") or "")
        if plan not in PLANS:
            raise ApiError(400, "bad_request", f"plan must be one of: {', '.join(PLANS)}")
        if not self.config["billing"]:
            raise ApiError(409, "billing_off", "billing is off on this server")
        current = self.plan_of(self.store.one("SELECT * FROM users WHERE id = ?", user["id"]))
        if (
            current
            and self.plan_view(
                {**user, **self.store.one("SELECT * FROM users WHERE id = ?", user["id"])}
            )["renews"]
        ):
            raise ApiError(
                409, "has_plan",
                f"you are on the {current['name']} plan; to change plans, cancel it from your "
                "payment receipt email or ask support, then pick the new one",
            )  # fmt: skip
        started = self.payments.create_subscription(
            plan,
            {"email": user["email"], "user_id": user["id"], "return_url": self.config["public_url"] + "/app"},
        )  # fmt: skip
        self.store.audit(user["id"], "billing.subscribe", {"plan": plan})
        if started.get("state"):
            self.apply_plan_state(started["state"])
        return {"checkoutUrl": started.get("checkoutUrl"), **self.billing(user)}

    def confirm_plan(self, user, body):
        state = self.payments.subscription(body.get("subscriptionId"))
        if not state or state["user"] != user["id"]:
            raise ApiError(402, "not_paid", "the subscription has not started")
        self.apply_plan_state(state)
        return self.billing(user)

    def list_keys(self, user):
        rows = self.store.all(
            "SELECT * FROM api_keys WHERE user_id = ? AND kind = 'api' ORDER BY created_at",
            user["id"],
        )
        return [
            {"id": r["id"], "name": r["name"], "prefix": r["prefix"], "kind": r["kind"],
             "createdAt": r["created_at"], "lastUsedAt": r["last_used_at"]}
            for r in rows
        ]  # fmt: skip

    def create_key(self, user, body):
        name = str(body.get("name") or "bot")
        token = self.issue_key(user["id"], name, "api")
        self.store.audit(user["id"], "key.create", {"name": name})
        return {"apiKey": token, "note": "store it now; it is not shown again"}

    def delete_key(self, user, key_id):
        cursor = self.store.run(
            "DELETE FROM api_keys WHERE id = ? AND user_id = ?", key_id, user["id"]
        )
        if cursor.rowcount == 0:
            raise ApiError(404, "not_found", "no such key")
        self.store.audit(user["id"], "key.delete", {"id": key_id})
        return {"deleted": key_id}

    # ------------------------------------------------------------ billing

    def rate(self, cpu, memory_gib):
        """Price of one running hour, in micro units."""
        return cpu * self.config["price_cpu_hour"] + memory_gib * self.config["price_gib_hour"]

    def ledger(self, user_id, amount, kind, reference):
        self.store.run(
            "INSERT INTO ledger (user_id, amount, kind, reference, at) VALUES (?, ?, ?, ?, ?)",
            user_id, amount, kind, reference, now(),
        )  # fmt: skip

    def hourly(self, user, cpu, memory_gib, at=None):
        """What one running hour of this size costs the user from the wallet now."""
        if self.plan_of(user, at):
            return (
                0
                if self.plan_left(user, at) > 0
                else round(self.config["extra_hour"] * weight(cpu, memory_gib))
            )
        return self.rate(cpu, memory_gib)

    def require_funds(self, user, cpu, memory_gib):
        if not self.config["billing"]:
            return
        user = self.store.one("SELECT * FROM users WHERE id = ?", user["id"])
        needed = self.hourly(user, cpu, memory_gib) * MIN_RUNTIME // 3600
        if needed == 0:
            return
        balance = self.store.one("SELECT balance FROM users WHERE id = ?", user["id"])["balance"]
        if balance < needed:
            raise ApiError(
                402,
                "insufficient_credit",
                f"balance {self.fmt(balance)} is too low; add credit (this PC needs at least "
                f"{self.fmt(needed)} for 10 minutes)",
            )

    def charge(self, pc, until):
        """Charge a running PC's usage up to `until` (Unix time)."""
        start = pc["metered_at"] or until
        seconds = until - start
        if seconds <= 0:
            return 0
        day = time.strftime("%Y-%m-%d", time.gmtime(until))
        with self.store.tx():
            amount, covered = 0, 0
            if self.config["billing"]:
                user = self.store.one("SELECT * FROM users WHERE id = ?", pc["user_id"])
                if self.plan_of(user, until):
                    # Computer-hours come from the plan first, the rest at the extra-hour price.
                    needed = round(weight(pc["cpu"], pc["memory_gib"]) * seconds * MICRO / 3600)
                    covered = min(needed, self.plan_left(user, until))
                    amount = (needed - covered) * self.config["extra_hour"] // MICRO
                    self.store.run(
                        "INSERT INTO plan_usage VALUES (?, ?, ?) ON CONFLICT(user_id, month) "
                        "DO UPDATE SET used = used + excluded.used",
                        pc["user_id"], month(until), covered,
                    )  # fmt: skip
                else:
                    amount = self.rate(pc["cpu"], pc["memory_gib"]) * seconds // 3600
            self.store.run(
                "UPDATE pcs SET metered_at = ?, cost = cost + ? WHERE id = ?",
                until,
                amount,
                pc["id"],
            )
            self.store.run(
                "UPDATE users SET balance = balance - ? WHERE id = ?", amount, pc["user_id"]
            )
            self.store.run(
                "INSERT INTO usage_daily VALUES (?, ?, ?, ?, ?) ON CONFLICT(pc_id, day) DO UPDATE "
                "SET seconds = seconds + excluded.seconds, amount = amount + excluded.amount",
                pc["user_id"], pc["id"], day, seconds, amount,
            )  # fmt: skip
        pc["metered_at"] = until
        return amount

    def settle(self, pc, status):
        """Charge up to now (or the expiry), then record a PC that stopped running."""
        if pc["status"] == "running":
            self.charge(pc, min(now(), pc["expires_at"] or now()))
        if status != "running":
            self.desktops.close(pc["id"])
            self.bots_tunnels.close(pc["id"])
        self.store.run(
            "UPDATE pcs SET status = ?, metered_at = NULL, updated_at = ? WHERE id = ?",
            status,
            now(),
            pc["id"],
        )
        pc["status"] = status

    def pricing(self):
        c = self.config
        sizes = [(1, 2), (2, 4), (c["max_cpu"], c["max_memory_gib"])]
        return {
            "billing": c["billing"],
            "currency": c["currency"],
            "symbol": symbol(c["currency"]),
            "cpuHour": c["price_cpu_hour"] / MICRO,
            "gibHour": c["price_gib_hour"] / MICRO,
            "signupCredit": c["signup_credit"] / MICRO,
            "signupCreditText": self.fmt(c["signup_credit"]),
            "plans": self.plan_catalog(),
            "sizes": [
                {"cpu": cpu, "memoryGiB": mem, "perHourText": self.fmt(self.rate(cpu, mem))}
                for cpu, mem in dict.fromkeys(sizes)
                if cpu <= c["max_cpu"] and mem <= c["max_memory_gib"]
            ],
        }

    def billing(self, user):
        balance = self.store.one("SELECT balance FROM users WHERE id = ?", user["id"])["balance"]
        running = self.store.all(
            "SELECT * FROM pcs WHERE user_id = ? AND status = 'running'", user["id"]
        )
        user = self.store.one("SELECT * FROM users WHERE id = ?", user["id"])
        burn = sum(self.hourly(user, p["cpu"], p["memory_gib"]) for p in running)
        plan_burn = sum(weight(p["cpu"], p["memory_gib"]) for p in running)
        ledger = self.store.all(
            "SELECT amount, kind, reference, at FROM ledger WHERE user_id = ? ORDER BY id DESC LIMIT 50",
            user["id"],
        )
        usage = self.store.all(
            "SELECT day, SUM(seconds) AS seconds, SUM(amount) AS amount FROM usage_daily "
            "WHERE user_id = ? GROUP BY day ORDER BY day DESC LIMIT 30",
            user["id"],
        )
        return {
            "enabled": self.config["billing"],
            "currency": self.config["currency"],
            "symbol": symbol(self.config["currency"]),
            "topupChoices": [self.config["min_topup"] * factor / MICRO for factor in (1, 4, 10)],
            "balance": balance / MICRO,
            "balanceText": self.fmt(balance),
            "burnPerHour": burn / MICRO,
            "burnPerHourText": self.fmt(burn),
            "hoursLeft": round(balance / burn, 1) if burn else None,
            "prices": {
                "cpuHour": self.config["price_cpu_hour"] / MICRO,
                "gibHour": self.config["price_gib_hour"] / MICRO,
                "signupCredit": self.config["signup_credit"] / MICRO,
                "minTopup": self.config["min_topup"] / MICRO,
            },
            "payments": self.payments.public(),
            "plan": self.plan_view(user),
            "planBurn": plan_burn,
            "plans": self.plan_catalog(),
            "ledger": [
                {**r, "amount": r["amount"] / MICRO, "amountText": self.fmt(r["amount"])}
                for r in ledger
            ],
            "usage": [
                {
                    "day": r["day"],
                    "hours": round(r["seconds"] / 3600, 2),
                    "amount": r["amount"] / MICRO,
                    "amountText": self.fmt(r["amount"]),
                }
                for r in usage
            ],  # fmt: skip
        }

    def create_order(self, user, body):
        amount = body.get("amount")
        if not isinstance(amount, (int, float)) or isinstance(amount, bool):
            raise ApiError(400, "bad_request", "amount must be a number")
        micro = round(amount * MICRO)
        if micro < self.config["min_topup"] or micro > 1_000_000 * MICRO:
            raise ApiError(
                400, "bad_request", f"minimum top-up is {self.fmt(self.config['min_topup'])}"
            )
        minor = micro // 10_000  # cents or paise
        order = self.payments.create_order(
            minor,
            self.config["currency"],
            new_id("rcpt"),
            {
                "email": user["email"],
                "user_id": user["id"],
                "return_url": self.config["public_url"] + "/app",
            },
        )
        self.store.run(
            "INSERT INTO orders VALUES (?, ?, ?, 'created', ?, NULL, ?)",
            order["id"], user["id"], micro, self.payments.name, now(),
        )  # fmt: skip
        self.store.audit(user["id"], "billing.order", {"order": order["id"], "amount": amount})
        return {
            "orderId": order["id"],
            "amountMinor": minor,
            "currency": self.config["currency"],
            "checkoutUrl": order.get("checkoutUrl"),
            **self.payments.public(),
            "email": user["email"],
        }

    def verify_payment(self, user, body):
        order_id = str(body.get("orderId", ""))
        order = self.store.one(
            "SELECT * FROM orders WHERE id = ? AND user_id = ?", order_id, user["id"]
        )
        if not order:
            raise ApiError(404, "not_found", "no such order")
        if order["status"] != "paid":
            payment_id = self.payments.confirm(order_id, body)
            if not payment_id:
                raise ApiError(402, "not_paid", "the payment has not gone through")
            self.credit_order(order_id, payment_id)
        return self.billing(user)

    def webhook(self, raw, headers):
        for event in self.payments.webhook(raw, headers):
            if isinstance(event, dict):
                self.apply_plan_state(event)
            else:
                self.credit_order(*event)
        return {"ok": True}

    def credit_order(self, order_id, payment_id):
        """Idempotent: the checkout callback and the webhook may both arrive."""
        with self.store.tx():
            order = self.store.one("SELECT * FROM orders WHERE id = ?", order_id)
            if not order or order["status"] == "paid":
                return
            self.store.run(
                "UPDATE orders SET status = 'paid', payment_id = ? WHERE id = ?",
                payment_id,
                order_id,
            )
            self.store.run(
                "UPDATE users SET balance = balance + ? WHERE id = ?",
                order["amount"],
                order["user_id"],
            )
            self.ledger(order["user_id"], order["amount"], "topup", order_id)
        self.store.audit(
            order["user_id"], "billing.paid", {"order": order_id, "payment": payment_id}
        )
        email = self.store.one("SELECT email FROM users WHERE id = ?", order["user_id"])["email"]
        self.alerts.admin(f"Payment received: {self.fmt(order['amount'])} from {email}")

    # ------------------------------------------------------------ PCs

    def pc(self, user, pc_id, *, ready=True):
        row = self.store.one(
            "SELECT * FROM pcs WHERE id = ? AND user_id = ? AND status != 'deleted'",
            pc_id,
            user["id"],
        )
        if not row:
            raise ApiError(404, "not_found", "no such pc")
        if ready and not row["handle"]:
            raise ApiError(409, "not_ready", f"pc is {row['status']}")
        return row

    def pc_view(self, row):
        rate = self.rate(row["cpu"], row["memory_gib"])
        return {
            "id": row["id"],
            "name": row["name"],
            "status": row["status"],
            "cpu": row["cpu"],
            "memoryGiB": row["memory_gib"],
            "ttl": row["ttl"],
            "disposable": bool(row["disposable"]),
            "vm": bool(row["vm"]),
            "error": row["error"],
            "expiresAt": row["expires_at"] if row["status"] == "running" else None,
            "pricePerHour": rate / MICRO,
            "pricePerHourText": self.fmt(rate),
            "cost": row["cost"] / MICRO,
            "costText": self.fmt(row["cost"]),
            "desktop": row["id"] in self.desktops.active(),
            "agent": row["kind"] == "agent",
            "bots": row["kind"] == "bots",
            "botsUrl": f"https://{row['bots_host']}" if row["bots_host"] else None,
            "sandboxId": row["boat_id"],
            "createdAt": row["created_at"],
            "updatedAt": row["updated_at"],
        }

    def bounded(self, body, field, default, low, high):
        value = body.get(field, default)
        if not isinstance(value, int) or isinstance(value, bool) or not low <= value <= high:
            raise ApiError(
                400, "bad_request", f"{field} must be a whole number from {low} to {high}"
            )
        return value

    def create_pc(self, user, body, *, boat_name=None):
        """Create a PC. An agent PC ("agent": true) is set up for agent clients
        (see guest.py) in the background: it reads 'creating' until it is ready."""
        if self.config["require_verify"] and not user["verified"]:
            raise ApiError(403, "verify_email", "confirm your email first; check your inbox")
        limits = self.limits(user)
        bots = bool(body.get("bots", False))
        if bots and not self.config["bots_domain"]:
            raise ApiError(503, "bots_off", "AI bots are not set up on this server yet")
        agent = bool(body.get("agent", False)) or bots
        cpu = self.bounded(
            body, "cpu", min(2, limits["maxCpu"]) if agent else 1, 1, limits["maxCpu"]
        )
        memory = self.bounded(
            body,
            "memoryGiB",
            min(4, limits["maxMemoryGiB"]) if agent else 2,
            1,
            limits["maxMemoryGiB"],
        )
        ttl = self.bounded(body, "ttl", 3600, 60, limits["maxTtl"])
        disposable = bool(body.get("disposable", False))
        fallback = "ai-bots" if bots else "agent-pc" if agent else "my-pc"
        name = re.sub(r"[^\w .-]", "", str(body.get("name") or fallback))[:48] or fallback
        self.require_funds(user, cpu, memory)
        pc_id = new_id("pc")
        boat_id = (
            "bx_" + "".join(secrets.choice(BOAT_ALPHABET) for _ in range(8))
            if agent and not bots
            else None
        )
        bots_host = None
        if bots:
            slug = "".join(secrets.choice(BOAT_ALPHABET) for _ in range(10))
            bots_host = f"{slug}.{self.config['bots_domain']}"
        kind = "bots" if bots else "agent" if agent else "pc"
        # The count and the insert must not interleave, or two requests pass one slot.
        with self.create_lock:
            active = self.store.one(
                "SELECT COUNT(*) AS n FROM pcs WHERE user_id = ? AND status NOT IN ('deleted', 'failed')",
                user["id"],
            )["n"]
            if active >= limits["maxPcs"]:
                raise ApiError(
                    403, "quota", f"you can keep at most {limits['maxPcs']} PCs; delete one first"
                )
            self.store.run(
                "INSERT INTO pcs (id, user_id, name, status, cpu, memory_gib, ttl, disposable, vm, "
                "kind, boat_id, boat_name, bots_host, created_at, updated_at) "
                "VALUES (?, ?, ?, 'creating', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                pc_id, user["id"], name, cpu, memory, ttl, int(disposable),
                int(self.config["vm"]), kind, boat_id, boat_name, bots_host, now(), now(),
            )  # fmt: skip
        self.store.audit(user["id"], "pc.create", {"pc": pc_id, "kind": kind})
        if agent:
            self.in_background(
                pc_id, lambda: self.provision(user, pc_id, cpu, memory, ttl, disposable, name)
            )
            return self.pc_view(self.store.one("SELECT * FROM pcs WHERE id = ?", pc_id))
        self.provision(user, pc_id, cpu, memory, ttl, disposable, name)
        return self.pc_view(self.store.one("SELECT * FROM pcs WHERE id = ?", pc_id))

    def in_background(self, pc_id, work):
        def run():
            try:
                work()
            except ApiError:
                pass  # already recorded on the PC
            except Exception as error:  # noqa: BLE001
                sys.stderr.write(f"[setup {pc_id}] {error!r}\n")
                self.fail(pc_id, "internal error during setup")
            finally:
                self.provisioning.discard(pc_id)
                self.store.close_thread()

        self.provisioning.add(pc_id)
        threading.Thread(target=run, daemon=True).start()

    def fail(self, pc_id, message):
        failed = self.store.run(
            "UPDATE pcs SET status = 'failed', error = ?, updated_at = ? "
            "WHERE id = ? AND status IN ('creating', 'starting')",
            message[:500], now(), pc_id,
        ).rowcount  # fmt: skip
        if failed:
            self.alerts.admin(f"PC {pc_id} failed to start: {message[:200]}")

    def set_up_agent(self, pc_id, handle):
        """Install the agent helpers; the VM may still be booting, so retry a while."""
        deadline = time.monotonic() + 300
        while True:
            try:
                return self.guest.bootstrap(handle)
            except ApiError as error:
                if error.code == "pc_gone" or time.monotonic() > deadline:
                    raise
                time.sleep(5)

    def bots_key_name(self, pc_id):
        return f"AI bots {pc_id}"

    def set_up_bots(self, user, row, handle):
        """Start the PC's bot server. Its bots get their own cloud computers from this
        Naav account, through the Boat-compatible API and a key made for this PC."""
        self.store.run(
            "DELETE FROM api_keys WHERE user_id = ? AND name = ?",
            user["id"], self.bots_key_name(row["id"]),
        )  # fmt: skip
        token = self.issue_key(user["id"], self.bots_key_name(row["id"]), "api")
        config = self.config
        self.guest.set_up_bots(
            handle,
            remote=bool(remote_id(handle)),
            repo=config["bots_repo"],
            ref=config["bots_ref"],
            image=config["bots_image"],
            host=row["bots_host"],
            boat_api=config["public_url"] + "/api/v1",
            token=token,
        )

    def open_bots(self, user, pc_id):
        """A one-time link that signs this browser in to the PC's AI bots."""
        row = self.pc(user, pc_id)
        if row["kind"] != "bots":
            raise ApiError(409, "not_bots", "this PC has no AI bots")
        self.running(row)
        code = self.guarded(row, lambda: self.guest.pairing_code(row["handle"]))
        self.store.audit(user["id"], "pc.bots_open", {"pc": pc_id})
        return {"url": f"https://{row['bots_host']}/pair#code={code}"}

    # ------------------------------------------------------------ bot app on this server
    HUB_KEY = "Naav bots"

    def hub_mode(self):
        return bool(self.config["bots_domain"]) and self.config["bots_hub"] == "server"

    def hub_view(self, row):
        if row is None:
            return {"status": "none"}
        view = {"status": row["status"], "url": f"https://{row['host']}"}
        if row["status"] == "failed" and row["error"]:
            view["error"] = row["error"]
        return view

    def hub_row(self, user_id):
        return self.store.one("SELECT * FROM hubs WHERE user_id = ?", user_id)

    def my_hub(self, user):
        if not self.hub_mode():
            raise ApiError(503, "bots_off", "AI bots are not set up on this server yet")
        return self.hub_view(self.hub_row(user["id"]))

    def hub_port(self):
        taken = {r["port"] for r in self.store.all("SELECT port FROM hubs")}
        port = self.config["hub_port_base"]
        while port in taken or not free(port) or not free(port + 1):
            port += 2  # the stack may use the next port for its webhooks
        return port

    def mark_hub(self, hub_id, status, error=None):
        self.store.run(
            "UPDATE hubs SET status = ?, error = ?, updated_at = ? WHERE id = ?",
            status, error, now(), hub_id,
        )  # fmt: skip
        return self.store.one("SELECT * FROM hubs WHERE id = ?", hub_id)

    def open_hub(self, user):
        """The person's bot app: started on first use, with a one-time sign-in link once it
        answers. It runs on this server; its bots get PCs only when they need a computer."""
        if not self.hub_mode():
            raise ApiError(503, "bots_off", "AI bots are not set up on this server yet")
        if self.config["require_verify"] and not user["verified"]:
            raise ApiError(403, "verify_email", "confirm your email first; check your inbox")
        with self.hub_lock:
            row = self.hub_row(user["id"])
            if row is None:
                slug = "".join(secrets.choice(BOAT_ALPHABET) for _ in range(10))
                hub_id = new_id("hub")
                self.store.run(
                    "INSERT INTO hubs (id, user_id, host, port, status, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, 'starting', ?, ?)",
                    hub_id, user["id"], f"{slug}.{self.config['bots_domain']}", self.hub_port(), now(), now(),
                )  # fmt: skip
                row = self.hub_row(user["id"])
            elif row["status"] == "running" and not self.hubs.alive(row["id"], row["port"]):
                row = self.mark_hub(row["id"], "starting")
            elif row["status"] in ("failed", "stopped"):
                row = self.mark_hub(row["id"], "starting")
            if row["status"] == "starting" and row["id"] not in self.hub_starting:
                self.hub_starting.add(row["id"])
                threading.Thread(target=self.start_hub, args=(user, row), daemon=True).start()
        if row["status"] != "running":
            return self.hub_view(row)
        try:
            code = self.hubs.pairing_code(row["id"])
        except ApiError:
            with self.hub_lock:
                self.mark_hub(row["id"], "stopped")
            return self.open_hub(user)  # not answering: start it again
        self.store.audit(user["id"], "bots.open", {"hub": row["id"]})
        return {**self.hub_view(row), "link": f"https://{row['host']}/pair#code={code}"}

    def start_hub(self, user, row):
        try:
            self.store.run(
                "DELETE FROM api_keys WHERE user_id = ? AND name = ?", user["id"], self.HUB_KEY
            )
            token = self.issue_key(user["id"], self.HUB_KEY, "api")
            self.hubs.start(
                row["id"], port=row["port"], host=row["host"],
                boat_api=self.config["public_url"] + "/api/v1", token=token,
            )  # fmt: skip
            self.mark_hub(row["id"], "running")
        except ApiError as error:
            self.mark_hub(row["id"], "failed", error.message)
        except Exception as error:  # never leave it "starting" for good
            self.mark_hub(row["id"], "failed", f"the bot app could not start: {error}")
        finally:
            self.hub_starting.discard(row["id"])

    def hub_target(self, host):
        """The running bot app at this host name, if any."""
        if not host or not self.config["bots_domain"]:
            return None
        return self.store.one(
            "SELECT * FROM hubs WHERE host = ? AND status = 'running'", host.lower()
        )

    def bots_target(self, host):
        """The running PC that serves AI bots at this host name, if any."""
        if not host or not self.config["bots_domain"]:
            return None
        return self.store.one(
            "SELECT * FROM pcs WHERE bots_host = ? AND kind = 'bots' AND status = 'running'",
            host.lower(),
        )

    def provision(self, user, pc_id, cpu, memory, ttl, disposable, name):
        try:
            kind = self.store.one("SELECT kind FROM pcs WHERE id = ?", pc_id)["kind"]
            handle = self.backend.create(
                kind=kind,
                cpu=cpu,
                memory_gib=memory,
                ttl=ttl,
                disposable=disposable,
                owner=f"naav user {user['id']}",
                purpose=f"Naav PC {pc_id} ({name})",
            )
        except ApiError as error:
            self.fail(pc_id, error.message)
            raise
        started = now()
        self.store.run(
            "UPDATE pcs SET handle = ?, updated_at = ? WHERE id = ?", handle, started, pc_id
        )
        row = self.store.one("SELECT * FROM pcs WHERE id = ?", pc_id)
        if row["status"] != "creating":
            # Deleted while Raft was creating it: remove the new box as well.
            self.destroy(row, user["id"])
            return
        if row["kind"] in ("agent", "bots"):
            try:
                self.set_up_agent(pc_id, handle)
                if row["kind"] == "bots":
                    self.set_up_bots(user, row, handle)
            except ApiError as error:
                self.fail(pc_id, error.message)
                raise
        # Deleted while it was being set up: do not bring it back.
        started = now()
        self.store.run(
            "UPDATE pcs SET status = 'running', metered_at = ?, expires_at = ?, updated_at = ? "
            "WHERE id = ? AND status = 'creating'",
            started, started + ttl, started, pc_id,
        )  # fmt: skip

    def list_pcs(self, user):
        rows = self.store.all(
            "SELECT * FROM pcs WHERE user_id = ? AND status NOT IN ('deleted') ORDER BY created_at",
            user["id"],
        )
        return [self.pc_view(r) for r in rows]

    def gone(self, row):
        # Raft deleted it (disposable expiry or retention): reflect that and say so.
        self.settle(row, "deleted")
        raise ApiError(410, "pc_gone", "this pc no longer exists (it expired or was deleted)")

    def guarded(self, row, action):
        try:
            return action()
        except ApiError as error:
            if error.code == "pc_gone":
                self.gone(row)
            raise

    def get_pc(self, user, pc_id):
        row = self.pc(user, pc_id, ready=False)
        if not row["handle"]:
            return self.pc_view(row)  # still being made: nothing to ask the backend yet
        info = self.guarded(row, lambda: self.backend.info(row["handle"]))
        state = str(info.get("status") or info.get("state") or "").lower()
        if state:
            status = "running" if state == "running" else "stopped"
            if status != row["status"]:
                if status == "running":
                    self.store.run(
                        "UPDATE pcs SET status = 'running', metered_at = ? WHERE id = ?",
                        now(),
                        row["id"],
                    )
                    row["status"] = "running"
                else:
                    self.settle(row, status)
        return {
            **self.pc_view(self.store.one("SELECT * FROM pcs WHERE id = ?", row["id"])),
            "raft": info,
        }

    def running(self, row):
        if row["status"] != "running":
            raise ApiError(409, "not_running", "start the pc first")

    def exec_pc(self, user, pc_id, body):
        row = self.pc(user, pc_id)
        self.running(row)
        command = body.get("command")
        if isinstance(command, str):
            command = ["bash", "-lc", command]
        if (
            not isinstance(command, list)
            or not command
            or not all(isinstance(c, str) for c in command)
        ):
            raise ApiError(400, "bad_request", "command must be a string or a list of strings")
        detach = bool(body.get("detach", False))
        result = self.guarded(
            row,
            lambda: self.backend.exec(
                row["handle"], command, detach=detach, timeout=self.config["exec_timeout"]
            ),
        )
        if detach:
            job_id = new_id("job")
            self.store.run(
                "INSERT INTO jobs VALUES (?, ?, ?, ?, ?)",
                job_id, row["id"], result["job"], json.dumps(command), now(),
            )  # fmt: skip
            return {"job": job_id}
        return result

    def list_jobs(self, user, pc_id):
        row = self.pc(user, pc_id)
        jobs = self.store.all(
            "SELECT * FROM jobs WHERE pc_id = ? ORDER BY created_at DESC LIMIT 50", row["id"]
        )
        return [
            {"id": j["id"], "command": json.loads(j["command"]), "createdAt": j["created_at"]}
            for j in jobs
        ]

    def job(self, user, pc_id, job_id, action):
        row = self.pc(user, pc_id)
        job = self.store.one("SELECT * FROM jobs WHERE id = ? AND pc_id = ?", job_id, row["id"])
        if not job:
            raise ApiError(404, "not_found", "no such job")
        result = self.backend.simple(action, row["handle"], job["raft_job"])
        if action == "logs":
            return {"job": job_id, "output": result}
        if action == "cancel":
            return {"job": job_id, "cancelled": True}
        return {"job": job_id, **(result if isinstance(result, dict) else {"raw": result})}

    def lifecycle(self, user, pc_id, action, body):
        row = self.pc(user, pc_id)
        if action == "stop":
            self.running(row)
            self.guarded(row, lambda: self.backend.simple("stop", row["handle"]))
            self.settle(row, "deleted" if row["disposable"] else "stopped")
        elif action in ("resume", "extend"):
            if action == "resume" and row["status"] != "stopped":
                raise ApiError(409, "not_stopped", "only a stopped pc can be started")
            if action == "extend":
                self.running(row)
            ttl = self.bounded(body, "ttl", row["ttl"], 60, self.limits(user)["maxTtl"])
            if action == "resume":
                self.require_funds(user, row["cpu"], row["memory_gib"])
            else:
                self.charge(row, min(now(), row["expires_at"] or now()))
            if action == "resume" and row["kind"] in ("agent", "bots"):
                self.resume_agent(row, ttl)
                self.store.audit(user["id"], "pc.resume", {"pc": pc_id})
                return self.pc_view(self.store.one("SELECT * FROM pcs WHERE id = ?", row["id"]))
            self.guarded(row, lambda: self.backend.simple(action, "--ttl", str(ttl), row["handle"]))
            self.store.run(
                "UPDATE pcs SET ttl = ?, status = 'running', expires_at = ?, metered_at = ?, updated_at = ? "
                "WHERE id = ?",
                ttl, now() + ttl, now(), now(), row["id"],
            )  # fmt: skip
        elif action == "usage":
            self.running(row)
            return self.guarded(row, lambda: self.backend.simple("usage", row["handle"]))
        self.store.audit(user["id"], f"pc.{action}", {"pc": pc_id})
        return self.pc_view(self.store.one("SELECT * FROM pcs WHERE id = ?", row["id"]))

    def resume_agent(self, row, ttl):
        """Start a stopped agent PC in the background; it reads 'starting' until set up."""
        claimed = self.store.run(
            "UPDATE pcs SET status = 'starting', error = NULL, updated_at = ? "
            "WHERE id = ? AND status = 'stopped'",
            now(), row["id"],
        ).rowcount  # fmt: skip
        if not claimed:
            return False

        def work():
            try:
                self.guarded(
                    row, lambda: self.backend.simple("resume", "--ttl", str(ttl), row["handle"])
                )
                self.set_up_agent(row["id"], row["handle"])
            except ApiError as error:
                current = self.store.one("SELECT status FROM pcs WHERE id = ?", row["id"])
                if current and current["status"] == "starting":
                    # It may be running with setup unfinished; say what went wrong.
                    self.fail(row["id"], error.message)
                raise
            started = now()
            self.store.run(
                "UPDATE pcs SET ttl = ?, status = 'running', expires_at = ?, metered_at = ?, updated_at = ? "
                "WHERE id = ? AND status = 'starting'",
                ttl, started + ttl, started, started, row["id"],
            )  # fmt: skip

        self.in_background(row["id"], work)
        return True

    def destroy(self, row, actor):
        if row["handle"]:
            try:
                self.backend.simple("destroy", row["handle"], timeout=600)
            except ApiError as error:
                if error.code != "pc_gone":
                    raise
        self.settle(row, "deleted")
        if row["kind"] == "bots":
            self.store.run(
                "DELETE FROM api_keys WHERE user_id = ? AND name = ?",
                row["user_id"], self.bots_key_name(row["id"]),
            )  # fmt: skip
        self.store.audit(actor, "pc.delete", {"pc": row["id"]})
        return {"deleted": row["id"]}

    def delete_pc(self, user, pc_id):
        return self.destroy(self.pc(user, pc_id, ready=False), user["id"])

    def upload(self, user, pc_id, path, data):
        row = self.pc(user, pc_id)
        self.running(row)
        if not path.startswith("/"):
            raise ApiError(400, "bad_request", "path must be absolute, e.g. /workspace/app.py")
        with tempfile.TemporaryDirectory() as scratch:
            local = os.path.join(scratch, "upload")
            Path(local).write_bytes(data)
            self.guarded(row, lambda: self.backend.upload(row["handle"], local, path))
        return {"uploaded": path, "bytes": len(data)}

    def download(self, user, pc_id, path):
        row = self.pc(user, pc_id)
        self.running(row)
        if not path.startswith("/"):
            raise ApiError(400, "bad_request", "path must be absolute")
        with tempfile.TemporaryDirectory() as scratch:
            local = os.path.join(scratch, "download")
            self.guarded(row, lambda: self.backend.download(row["handle"], path, local))
            return Path(local).read_bytes()

    def open_desktop(self, user, pc_id):
        row = self.pc(user, pc_id)
        self.running(row)
        url = self.desktop_link(row)
        self.store.audit(user["id"], "pc.desktop", {"pc": pc_id})
        return {"url": url}

    def desktop_link(self, row, absolute=False):
        """A private link to the PC's desktop: Naav's own tunnel, or the cloud's link."""
        outside = getattr(self.backend, "desktop_url", None)
        url = outside and self.guarded(row, lambda: outside(row["handle"]))
        if url:
            return url
        token = self.guarded(row, lambda: self.desktops.link(row["id"], row["handle"]))
        return (self.config["public_url"] if absolute else "") + Desktops.url(token)

    def close_desktop(self, user, pc_id):
        row = self.pc(user, pc_id, ready=False)
        self.desktops.close(row["id"])
        return {"closed": True}

    # ------------------------------------------------------------ background

    def meter(self):
        """Charge running PCs, retire expired ones, stop PCs of users out of credit."""
        current = now()
        for pc in self.store.all(
            "SELECT * FROM pcs WHERE status = 'running' AND handle IS NOT NULL"
        ):
            if pc["expires_at"] and pc["expires_at"] <= current:
                # Raft's host timer stops (or deletes, if disposable) it at its deadline.
                self.settle(pc, "deleted" if pc["disposable"] else "stopped")
                self.store.audit(pc["user_id"], "pc.expired", {"pc": pc["id"]})
            else:
                self.charge(pc, current)
        if not self.config["billing"]:
            return
        broke = self.store.all(
            "SELECT DISTINCT u.* FROM users u JOIN pcs p ON p.user_id = u.id "
            "WHERE p.status = 'running' AND u.balance <= 0"
        )
        for user in broke:
            if self.plan_left(user) > 0:
                continue  # the plan's hours still cover it
            for pc in self.store.all(
                "SELECT * FROM pcs WHERE user_id = ? AND status = 'running'", user["id"]
            ):
                try:
                    self.backend.simple("stop", pc["handle"])
                except ApiError as error:
                    if error.code != "pc_gone":
                        sys.stderr.write(f"[meter] could not stop {pc['id']}: {error.message}\n")
                        continue
                self.settle(pc, "deleted" if pc["disposable"] else "stopped")
                self.store.audit(user["id"], "pc.stopped_no_credit", {"pc": pc["id"]})
            self.alerts.admin(f"Out of credit, PCs stopped: {user['email']}")
            self.mailer.send(
                user["email"],
                "Your Naav PCs were stopped",
                "Your credit ran out, so your running PCs were stopped. Their disks are kept "
                "(throwaway PCs are deleted). Add credit in the dashboard to start them again.",
            )

    def reconcile(self):
        """Match our records with what Raft really has."""
        for pc in self.store.all(
            "SELECT id FROM pcs WHERE status IN ('creating', 'starting') AND updated_at < ?",
            now() - SETUP_DEADLINE,
        ):
            if pc["id"] not in self.provisioning:
                self.fail(pc["id"], "setup did not finish in time")
        try:
            states = self.backend.states()
        except ApiError as error:
            sys.stderr.write(f"[reconcile] skipped: {error.message}\n")
            return
        for pc in self.store.all(
            "SELECT * FROM pcs WHERE status IN ('running', 'stopped') AND handle IS NOT NULL"
        ):
            state = states.get(pc["handle"])
            if state is None:
                self.settle(pc, "deleted")
                self.store.audit(pc["user_id"], "pc.vanished", {"pc": pc["id"]})
            elif state.lower() != "running" and pc["status"] == "running":
                self.settle(pc, "stopped")
            elif state.lower() == "running" and pc["status"] == "stopped":
                self.store.run(
                    "UPDATE pcs SET status = 'running', metered_at = ?, updated_at = ? WHERE id = ?",
                    now(), now(), pc["id"],
                )  # fmt: skip

    # ------------------------------------------------------------ admin

    def admin_only(self, user):
        if not user["is_admin"]:
            raise ApiError(403, "forbidden", "admins only")

    def admin_stats(self, user):
        self.admin_only(user)
        one = self.store.one
        return {
            "users": one("SELECT COUNT(*) AS n FROM users")["n"],
            "pcsRunning": one("SELECT COUNT(*) AS n FROM pcs WHERE status = 'running'")["n"],
            "pcsStopped": one("SELECT COUNT(*) AS n FROM pcs WHERE status = 'stopped'")["n"],
            "revenueText": self.fmt(
                one("SELECT COALESCE(SUM(amount), 0) AS n FROM ledger WHERE kind = 'topup'")["n"]
            ),
            "usageTodayText": self.fmt(
                one(
                    "SELECT COALESCE(SUM(amount), 0) AS n FROM usage_daily WHERE day = ?",
                    time.strftime("%Y-%m-%d", time.gmtime()),
                )["n"]
            ),
            "desktopsOpen": len(self.desktops.active()),
        }

    def admin_users(self, user):
        self.admin_only(user)
        rows = self.store.all(
            "SELECT u.*, (SELECT COUNT(*) FROM pcs p WHERE p.user_id = u.id AND p.status IN "
            "('running', 'stopped')) AS pcs FROM users u ORDER BY u.created_at DESC LIMIT 500"
        )
        return [
            {"id": r["id"], "email": r["email"], "admin": bool(r["is_admin"]), "verified": bool(r["verified"]),
             "disabled": bool(r["disabled"]), "balanceText": self.fmt(r["balance"]), "pcs": r["pcs"],
             "maxPcs": r["max_pcs"] or self.config["max_pcs"], "createdAt": r["created_at"],
             "plan": (self.plan_of(r) or {}).get("id", ""), "planUntil": r["plan_until"]}
            for r in rows
        ]  # fmt: skip

    def admin_update_user(self, user, target_id, body):
        self.admin_only(user)
        target = self.store.one("SELECT * FROM users WHERE id = ?", target_id)
        if not target:
            raise ApiError(404, "not_found", "no such user")
        if "disabled" in body:
            if target_id == user["id"]:
                raise ApiError(400, "bad_request", "you cannot disable yourself")
            self.store.run(
                "UPDATE users SET disabled = ? WHERE id = ?", int(bool(body["disabled"])), target_id
            )
            if body["disabled"]:
                self.store.run(
                    "DELETE FROM api_keys WHERE user_id = ? AND kind = 'session'", target_id
                )
                for pc in self.store.all(
                    "SELECT * FROM pcs WHERE user_id = ? AND status = 'running'", target_id
                ):
                    try:
                        self.backend.simple("stop", pc["handle"])
                    except ApiError:
                        pass
                    self.settle(pc, "deleted" if pc["disposable"] else "stopped")
                hub = self.hub_row(target_id)
                if hub and hub["status"] != "stopped":
                    try:
                        self.hubs.stop(hub["id"])
                    except ApiError:
                        pass
                    self.mark_hub(hub["id"], "stopped")
        if "maxPcs" in body:
            self.store.run(
                "UPDATE users SET max_pcs = ? WHERE id = ?",
                self.bounded(body, "maxPcs", 0, 0, 1000) or None,
                target_id,
            )
        if "verified" in body:
            self.store.run(
                "UPDATE users SET verified = ? WHERE id = ?", int(bool(body["verified"])), target_id
            )
        if "plan" in body:
            # An admin grant: the plan for a number of days (30 unless given), or "" to end it.
            plan = str(body["plan"] or "")
            days = self.bounded(body, "planDays", 30, 1, 3660)
            self.set_plan(target_id, plan, now() + days * 86400 if plan else 0, "admin", user["id"])
        if "credit" in body:
            amount = body["credit"]
            if (
                not isinstance(amount, (int, float))
                or isinstance(amount, bool)
                or abs(amount) > 1_000_000
            ):
                raise ApiError(400, "bad_request", "credit must be a number")
            micro = round(amount * MICRO)
            with self.store.tx():
                self.store.run(
                    "UPDATE users SET balance = balance + ? WHERE id = ?", micro, target_id
                )
                self.ledger(target_id, micro, "admin_grant", user["id"])
        self.store.audit(user["id"], "admin.user", {"user": target_id, **body})
        return next(u for u in self.admin_users(user) if u["id"] == target_id)

    def admin_pcs(self, user):
        self.admin_only(user)
        rows = self.store.all(
            "SELECT p.*, u.email FROM pcs p JOIN users u ON u.id = p.user_id "
            "WHERE p.status IN ('running', 'stopped', 'creating', 'failed') ORDER BY p.created_at DESC LIMIT 500"
        )
        return [
            {**self.pc_view(r), "email": r["email"], "handle": r["handle"],
             "where": self.where(r["handle"])}
            for r in rows
        ]  # fmt: skip

    def admin_delete_pc(self, user, pc_id):
        self.admin_only(user)
        row = self.store.one("SELECT * FROM pcs WHERE id = ? AND status != 'deleted'", pc_id)
        if not row:
            raise ApiError(404, "not_found", "no such pc")
        return self.destroy(row, user["id"])

    def where(self, handle):
        where = getattr(self.backend, "where", None)
        return where(handle) if where else "Naav"

    def admin_placement(self, user):
        self.admin_only(user)
        mode, limit = placement(self.store, self.config)
        places = {}
        for row in self.store.all(
            "SELECT handle FROM pcs WHERE status IN ('running', 'stopped', 'starting') "
            "AND handle IS NOT NULL"
        ):
            place = remote_id(row["handle"]) or "local"
            places[place] = places.get(place, 0) + 1
        key = boat_key(self.store, self.config)
        servers = [
            {"id": r["id"], "name": r["name"], "url": r["api"], "enabled": bool(r["enabled"]),
             "apiKey": self.masked(r["api_key"]), "pcs": places.get(r["id"], 0)}
            for r in self.store.all("SELECT * FROM servers ORDER BY created_at")
        ]  # fmt: skip
        choices = {"auto", "local"} | ({"boat"} if key else set())
        choices |= {x["id"] for x in servers if x["enabled"]}
        return {
            "mode": mode if mode in choices else "local",
            "localLimit": limit,
            "boatReady": bool(key),
            # Never a key itself: just enough to tell keys apart.
            "boatKey": self.masked(key),
            "boatKeyFrom": "dashboard"
            if self.store.setting("boat_key")
            else ("server" if key else ""),
            "servers": servers,
            "pcs": {"local": places.get("local", 0), "boat": places.get("boat", 0)},
        }

    @staticmethod
    def masked(key):
        return f"…{key[-4:]}" if len(key) > 8 else ("set" if key else "")

    @staticmethod
    def key_field(body, field, what):
        key = body.get(field)
        if not isinstance(key, str) or len(key) > 512 or any(c.isspace() for c in key.strip()):
            raise ApiError(400, "bad_request", f"{field} must be {what}")
        return key.strip()

    def admin_set_placement(self, user, body):
        self.admin_only(user)
        if "boatKey" in body:
            key = self.key_field(body, "boatKey", "a boat.dev API key")
            if key:
                Remotes.check_key(self.config["boat_api"], key, "boat.dev")
            self.store.set_setting("boat_key", key)
            self.store.audit(user["id"], "admin.boat_key", {"set": bool(key)})
        if "mode" in body:
            mode = body["mode"]
            server = isinstance(mode, str) and self.store.one(
                "SELECT enabled FROM servers WHERE id = ?", mode
            )
            if mode not in ("auto", "local", "boat") and not server:
                raise ApiError(400, "bad_request", "mode must be auto, local, boat or a server id")
            if mode == "boat" and not boat_key(self.store, self.config):
                raise ApiError(409, "boat_off", "add a boat.dev API key first")
            if server and not server["enabled"]:
                raise ApiError(409, "server_off", "turn that server on first")
            self.store.set_setting("placement", mode)
        if "localLimit" in body:
            self.store.set_setting("local_limit", self.bounded(body, "localLimit", 0, 0, 100000))
        self.store.audit(
            user["id"], "admin.placement", {k: body.get(k) for k in ("mode", "localLimit")}
        )
        return self.admin_placement(user)

    def server_name(self, body):
        name = str(body.get("name") or "").strip()
        if not 1 <= len(name) <= 60 or "\n" in name:
            raise ApiError(400, "bad_request", "give the server a name of up to 60 characters")
        return name

    def admin_add_server(self, user, body):
        """Another server that runs Naav: its URL and an API key of an account there."""
        self.admin_only(user)
        name = self.server_name(body)
        api = api_base(body.get("url"))
        key = self.key_field(body, "apiKey", "an API key of that server")
        if not key:
            raise ApiError(400, "bad_request", "add the server's API key")
        Remotes.check_key(api, key, name)
        server_id = new_id("srv")
        self.store.run(
            "INSERT INTO servers (id, name, api, api_key, enabled, created_at) VALUES (?, ?, ?, ?, 1, ?)",
            server_id, name, api, key, now(),
        )  # fmt: skip
        self.store.audit(user["id"], "admin.server_add", {"server": server_id, "url": api})
        return self.admin_placement(user)

    def admin_server(self, server_id):
        row = self.store.one("SELECT * FROM servers WHERE id = ?", server_id)
        if not row:
            raise ApiError(404, "not_found", "no such server")
        return row

    def admin_update_server(self, user, server_id, body):
        self.admin_only(user)
        row = self.admin_server(server_id)
        name = self.server_name(body) if "name" in body else row["name"]
        api = api_base(body["url"]) if "url" in body else row["api"]
        key = (
            self.key_field(body, "apiKey", "an API key of that server")
            if body.get("apiKey")
            else row["api_key"]
        )
        if (api, key) != (row["api"], row["api_key"]):
            Remotes.check_key(api, key, name)
        enabled = int(bool(body.get("enabled", row["enabled"])))
        self.store.run(
            "UPDATE servers SET name = ?, api = ?, api_key = ?, enabled = ? WHERE id = ?",
            name, api, key, enabled, server_id,
        )  # fmt: skip
        self.store.audit(
            user["id"], "admin.server_update", {"server": server_id, "enabled": bool(enabled)}
        )
        return self.admin_placement(user)

    def admin_delete_server(self, user, server_id):
        self.admin_only(user)
        self.admin_server(server_id)
        busy = self.store.one(
            "SELECT COUNT(*) AS n FROM pcs WHERE status NOT IN ('deleted', 'failed') AND handle LIKE ?",
            server_id + ":%",
        )["n"]
        if busy:
            raise ApiError(
                409,
                "server_busy",
                f"{busy} PCs still run there; delete them or turn the server off",
            )
        self.store.run("DELETE FROM servers WHERE id = ?", server_id)
        if self.store.setting("placement") == server_id:
            self.store.set_setting("placement", "auto")
        self.store.audit(user["id"], "admin.server_delete", {"server": server_id})
        return self.admin_placement(user)

    def admin_audit(self, user):
        self.admin_only(user)
        rows = self.store.all(
            "SELECT a.*, u.email FROM audit a LEFT JOIN users u ON u.id = a.user_id ORDER BY a.at DESC LIMIT 200"
        )
        return [
            {"at": r["at"], "email": r["email"], "action": r["action"], "detail": r["detail"]}
            for r in rows
        ]
