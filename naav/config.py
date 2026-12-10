"""Naav settings, all from environment variables. See README.md for the table."""

import os
import shlex
import sys
from pathlib import Path

VERSION = "0.2.0"
HERE = Path(__file__).resolve().parent


def env_int(name, default):
    return int(os.environ.get(name, default))


def env_float(name, default):
    return float(os.environ.get(name, default))


def env_bool(name, default):
    return os.environ.get(name, "1" if default else "0") == "1"


MICRO = 1_000_000  # balances are integer millionths of one currency unit


def load():
    backend = os.environ.get("NAAV_BACKEND", "raft")
    smtp = os.environ.get("NAAV_SMTP_HOST", "")
    zepto = os.environ.get("NAAV_ZEPTOMAIL_TOKEN", "")
    return {
        "host": os.environ.get("NAAV_HOST", "127.0.0.1"),
        "port": env_int("NAAV_PORT", 8080),
        "public_url": os.environ.get("NAAV_PUBLIC_URL", "http://127.0.0.1:8080").rstrip("/"),
        "db": os.environ.get("NAAV_DB", str(HERE / "naav.db")),
        "backend": backend,
        # Command that runs the Raft CLI, e.g. "raft" or "python3 /opt/raft/raft.py".
        "raft": shlex.split(
            os.environ.get("NAAV_RAFT", f"{sys.executable} {HERE.parent / 'raft.py'}")
        ),
        "location": os.environ.get("NAAV_LOCATION", ""),
        # Raft containers share the host kernel. Strangers must get VMs.
        "vm": env_bool("NAAV_VM", True),
        "signup_open": env_bool("NAAV_SIGNUP", True),
        "require_verify": env_bool("NAAV_REQUIRE_VERIFY", bool(smtp or zepto)),
        "max_pcs": env_int("NAAV_MAX_PCS", 3),
        "max_cpu": env_int("NAAV_MAX_CPU", 2),
        "max_memory_gib": env_int("NAAV_MAX_MEMORY_GIB", 4),
        "max_ttl": env_int("NAAV_MAX_TTL", 86400),
        "exec_timeout": env_int("NAAV_EXEC_TIMEOUT", 300),
        "max_upload": env_int("NAAV_MAX_UPLOAD", 50 * 1024 * 1024),
        "rate_per_minute": env_int("NAAV_RATE_PER_MINUTE", 120),
        # Behind Caddy/nginx: take the client IP from X-Forwarded-For for login limits.
        "trust_proxy": env_bool("NAAV_TRUST_PROXY", False),
        "login_per_minute": env_int("NAAV_LOGIN_PER_MINUTE", 10),
        # Billing
        "billing": env_bool("NAAV_BILLING", True),
        "currency": os.environ.get("NAAV_CURRENCY", "USD"),
        "price_cpu_hour": round(env_float("NAAV_PRICE_CPU_HOUR", 0.03) * MICRO),
        "price_gib_hour": round(env_float("NAAV_PRICE_GIB_HOUR", 0.01) * MICRO),
        "signup_credit": round(env_float("NAAV_SIGNUP_CREDIT", 1) * MICRO),
        "min_topup": round(env_float("NAAV_MIN_TOPUP", 5) * MICRO),
        # Monthly plans (naav/plans.py): price of a computer-hour past the allowance.
        "extra_hour": round(env_float("NAAV_EXTRA_HOUR", 0.05) * MICRO),
        "meter_seconds": env_int("NAAV_METER_SECONDS", 60),
        "reconcile_seconds": env_int("NAAV_RECONCILE_SECONDS", 300),
        # Payments: stripe, razorpay, fake (development: every order is paid at once) or none
        "payments": os.environ.get("NAAV_PAYMENTS", "fake" if backend == "mock" else "none"),
        "dodo_api_key": os.environ.get("NAAV_DODO_API_KEY", ""),
        "dodo_webhook_secret": os.environ.get("NAAV_DODO_WEBHOOK_SECRET", ""),
        "dodo_product_id": os.environ.get("NAAV_DODO_PRODUCT_ID", ""),
        "dodo_mode": os.environ.get("NAAV_DODO_MODE", "live"),
        # Subscription products for the monthly plans, one per plan.
        "dodo_plans": {
            plan: os.environ.get(f"NAAV_DODO_PLAN_{plan.upper()}", "")
            for plan in ("starter", "pro", "max")
        },
        "stripe_secret_key": os.environ.get("NAAV_STRIPE_SECRET_KEY", ""),
        "stripe_webhook_secret": os.environ.get("NAAV_STRIPE_WEBHOOK_SECRET", ""),
        "razorpay_key_id": os.environ.get("NAAV_RAZORPAY_KEY_ID", ""),
        "razorpay_key_secret": os.environ.get("NAAV_RAZORPAY_KEY_SECRET", ""),
        "razorpay_webhook_secret": os.environ.get("NAAV_RAZORPAY_WEBHOOK_SECRET", ""),
        # Email: ZeptoMail's API, or SMTP; without either, messages go to the server log
        "zeptomail_token": os.environ.get("NAAV_ZEPTOMAIL_TOKEN", ""),
        "zeptomail_url": os.environ.get(
            "NAAV_ZEPTOMAIL_URL", "https://api.zeptomail.in/v1.1/email"
        ),
        "smtp_host": smtp,
        "smtp_port": env_int("NAAV_SMTP_PORT", 587),
        "smtp_user": os.environ.get("NAAV_SMTP_USER", ""),
        "smtp_password": os.environ.get("NAAV_SMTP_PASSWORD", ""),
        "smtp_from": os.environ.get(
            "NAAV_MAIL_FROM", os.environ.get("NAAV_SMTP_FROM", "Naav <no-reply@localhost>")
        ),
        # WhatsApp alerts to the admin through a Whatomate server (an approved template
        # with one body variable, {{1}}, which carries the alert text).
        "whatomate_url": os.environ.get("NAAV_WHATOMATE_URL", "").rstrip("/"),
        "whatomate_key": os.environ.get("NAAV_WHATOMATE_KEY", ""),
        "whatomate_template": os.environ.get("NAAV_WHATOMATE_TEMPLATE", ""),
        "admin_whatsapp": os.environ.get("NAAV_ADMIN_WHATSAPP", ""),
        # AI bots: a PC can run its own bot server, reached at https://<name>.<bots_domain>.
        # Needs wildcard DNS for the domain pointing at Naav's HTTPS proxy.
        # boat.dev: PCs for when Naav's own servers are full (naav/cloud.py).
        "boat_key": os.environ.get("NAAV_BOAT_KEY", ""),
        "boat_api": os.environ.get("NAAV_BOAT_API", "https://boat.dev/api/v1").rstrip("/"),
        "boat_mode": os.environ.get("NAAV_BOAT_MODE", "auto"),
        "local_limit": env_int("NAAV_LOCAL_LIMIT", 0),
        "bots_domain": os.environ.get("NAAV_BOTS_DOMAIN", "").strip(".").lower(),
        "bots_repo": os.environ.get(
            "NAAV_BOTS_REPO", "https://github.com/fastlegalapp/OpenMausBot.git"
        ),
        "bots_ref": os.environ.get("NAAV_BOTS_REF", "main"),
        "bots_image": os.environ.get("NAAV_BOTS_IMAGE", "ghcr.io/milind-soni/openmausbot:latest"),
        # Where each person's bot app runs: "pc" (inside the person's own PC, the default)
        # or "server" (a small Docker stack on this server; README, "Bot app on the Naav server").
        "bots_hub": os.environ.get("NAAV_BOTS_HUB", "pc"),
        "hub_dir": os.environ.get("NAAV_HUB_DIR", str(HERE / "hubs")),
        "hub_port_base": env_int("NAAV_HUB_PORT_BASE", 9400),
        # Desktop
        "desktop_idle": env_int("NAAV_DESKTOP_IDLE", 1800),
        # A local copy of the PCs' noVNC web files (same version). Set, Naav serves them itself at
        # /novnc/ with caching, and only the desktop page and its WebSocket go through the PC's tunnel.
        "novnc_dir": os.environ.get("NAAV_NOVNC_DIR", ""),
        "desktop_ports": (
            env_int("NAAV_DESKTOP_PORT_MIN", 47000),
            env_int("NAAV_DESKTOP_PORT_MAX", 47999),
        ),
    }


SYMBOLS = {"USD": "$", "INR": "₹", "EUR": "€", "GBP": "£"}


def symbol(currency):
    return SYMBOLS.get(currency, currency + " ")


def money(micro, currency="USD"):
    value = micro / MICRO
    # Per-minute charges are fractions of a cent: show them instead of $0.00.
    digits = 4 if 0 < abs(value) < 0.01 else 2
    sign = "-" if value < 0 else ""
    return f"{sign}{symbol(currency)}{abs(value):,.{digits}f}"
