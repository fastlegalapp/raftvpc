"""Credit top-ups: Dodo Payments or Stripe (USD), Razorpay (INR), or 'fake' for development.

Every provider answers the same three questions:
  create_order  start a payment for an amount in minor units (cents, paise)
  confirm       did this order get paid? (called when the buyer comes back)
  webhook       which orders does this signed provider event say are paid?
"""

import base64
import hashlib
import hmac
import json
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request

from .errors import ApiError


def http(request, what):
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.loads(response.read())
    except urllib.error.HTTPError as error:
        detail = error.read().decode(errors="replace")[:300]
        raise ApiError(502, "payment_provider", f"{what} failed: {error.code} {detail}")
    except urllib.error.URLError as error:
        raise ApiError(502, "payment_provider", f"{what} failed: {error.reason}")


class NoPayments:
    name = "none"

    def create_order(self, amount_minor, currency, receipt, context):
        raise ApiError(
            503, "payments_off", "online payments are not set up; ask the admin for credit"
        )

    def confirm(self, order_id, body):
        return None

    def webhook(self, raw, headers):
        raise ApiError(400, "bad_signature", "no payment provider")

    def public(self):
        return {"provider": self.name}


class FakePayments(NoPayments):
    """Development only: every order counts as paid when the buyer confirms it."""

    name = "fake"

    def create_order(self, amount_minor, currency, receipt, context):
        return {"id": f"order_fake_{secrets.token_hex(6)}"}

    def confirm(self, order_id, body):
        return "pay_fake" if body.get("signature") == "fake" else None


class Stripe(NoPayments):
    """Stripe Checkout: Naav redirects the buyer to a Stripe-hosted page."""

    name = "stripe"
    API = "https://api.stripe.com/v1"
    TOLERANCE = 300  # seconds a webhook signature stays valid

    def __init__(self, secret_key, webhook_secret):
        if not secret_key:
            raise SystemExit("NAAV_PAYMENTS=stripe needs NAAV_STRIPE_SECRET_KEY")
        self.secret_key = secret_key
        self.webhook_secret = webhook_secret

    def call(self, method, path, fields=None):
        request = urllib.request.Request(
            self.API + path,
            data=urllib.parse.urlencode(fields).encode() if fields else None,
            method=method,
            headers={"Authorization": f"Bearer {self.secret_key}"},
        )
        return http(request, "Stripe")

    def create_order(self, amount_minor, currency, receipt, context):
        session = self.call(
            "POST",
            "/checkout/sessions",
            {
                "mode": "payment",
                "line_items[0][quantity]": 1,
                "line_items[0][price_data][currency]": currency.lower(),
                "line_items[0][price_data][unit_amount]": amount_minor,
                "line_items[0][price_data][product_data][name]": "Naav credit",
                "customer_email": context["email"],
                "client_reference_id": context["user_id"],
                "metadata[receipt]": receipt,
                "success_url": context["return_url"] + "?paid={CHECKOUT_SESSION_ID}#billing",
                "cancel_url": context["return_url"] + "#billing",
            },
        )
        return {"id": session["id"], "checkoutUrl": session["url"]}

    def confirm(self, order_id, body):
        # Never trust the redirect alone: ask Stripe.
        session = self.call("GET", f"/checkout/sessions/{urllib.parse.quote(order_id)}")
        if session.get("payment_status") == "paid":
            return session.get("payment_intent") or order_id
        return None

    def webhook(self, raw, headers):
        if not self.verify_webhook(raw, headers.get("Stripe-Signature")):
            raise ApiError(400, "bad_signature", "webhook signature mismatch")
        event = json.loads(raw)
        session = event.get("data", {}).get("object", {})
        if (
            event.get("type")
            in (
                "checkout.session.completed",
                "checkout.session.async_payment_succeeded",
            )
            and session.get("payment_status") == "paid"
        ):
            return [(session["id"], session.get("payment_intent") or session["id"])]
        return []

    def verify_webhook(self, raw, header, now=None):
        # https://docs.stripe.com/webhooks#verify-manually
        if not self.webhook_secret or not header:
            return False
        parts = [item.split("=", 1) for item in header.split(",") if "=" in item]
        stamp = next((value for key, value in parts if key == "t"), "")
        signatures = [value for key, value in parts if key == "v1"]
        if not stamp.isdigit() or abs((now or time.time()) - int(stamp)) > self.TOLERANCE:
            return False
        expected = hmac.new(
            self.webhook_secret.encode(), stamp.encode() + b"." + raw, hashlib.sha256
        ).hexdigest()
        return any(hmac.compare_digest(expected, signature) for signature in signatures)


class Dodo(NoPayments):
    """Dodo Payments checkout sessions for a one-time "pay what you want" product.

    Create the product in the Dodo dashboard (one-time, USD, Pay What You Want on,
    minimum price at or below Naav's smallest top-up); each session sets its amount.
    https://docs.dodopayments.com/developer-resources/checkout-session
    """

    name = "dodo"
    HOSTS = {"live": "https://live.dodopayments.com", "test": "https://test.dodopayments.com"}
    TOLERANCE = 300  # seconds a webhook signature stays valid

    def __init__(self, api_key, webhook_secret, product_id, mode="live"):
        if not api_key or not product_id:
            raise SystemExit("NAAV_PAYMENTS=dodo needs NAAV_DODO_API_KEY and NAAV_DODO_PRODUCT_ID")
        if mode not in self.HOSTS:
            raise SystemExit("NAAV_DODO_MODE must be live or test")
        self.api_key = api_key
        self.webhook_secret = webhook_secret
        self.product_id = product_id
        self.api = self.HOSTS[mode]

    def call(self, method, path, body=None):
        request = urllib.request.Request(
            self.api + path,
            data=json.dumps(body).encode() if body is not None else None,
            method=method,
            headers={"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"},
        )
        return http(request, "Dodo Payments")

    def create_order(self, amount_minor, currency, receipt, context):
        # Naav's order id is the receipt: Dodo returns the buyer with ?payment_id=... appended.
        session = self.call(
            "POST",
            "/checkouts",
            {
                "product_cart": [
                    {"product_id": self.product_id, "quantity": 1, "amount": amount_minor}
                ],
                "customer": {"email": context["email"], "name": context["email"].split("@")[0]},
                "billing_currency": currency,
                "return_url": context["return_url"] + "?paid=" + urllib.parse.quote(receipt),
                "metadata": {"naav_order": receipt, "naav_amount": str(amount_minor)},
            },
        )
        return {"id": receipt, "checkoutUrl": session["checkout_url"]}

    @staticmethod
    def paid(payment, order_id=None):
        """The Naav order a succeeded payment pays for, checked against what was asked."""
        metadata = payment.get("metadata") or {}
        order = metadata.get("naav_order")
        try:
            enough = (
                int(payment.get("total_amount") or 0) >= int(metadata.get("naav_amount") or 0) > 0
            )
        except (TypeError, ValueError):
            enough = False
        if payment.get("status", "succeeded") != "succeeded" or not order or not enough:
            return None
        if order_id is not None and order != order_id:
            return None
        return order

    def confirm(self, order_id, body):
        payment_id = str(body.get("paymentId") or "")
        if not payment_id.replace("_", "").isalnum():
            return None
        payment = self.call("GET", f"/payments/{urllib.parse.quote(payment_id)}")
        return payment_id if self.paid(payment, order_id) else None

    def webhook(self, raw, headers):
        if not self.verify_webhook(
            raw,
            headers.get("webhook-id"),
            headers.get("webhook-timestamp"),
            headers.get("webhook-signature"),
        ):
            raise ApiError(400, "bad_signature", "webhook signature mismatch")
        event = json.loads(raw)
        if event.get("type") != "payment.succeeded":
            return []
        payment = event.get("data") or {}
        order = self.paid({**payment, "status": "succeeded"})
        return [(order, payment.get("payment_id", ""))] if order else []

    def verify_webhook(self, raw, webhook_id, stamp, header, now=None):
        # Standard Webhooks: base64 HMAC-SHA256 of "id.timestamp.body" with the whsec_ key.
        if not self.webhook_secret or not webhook_id or not header or not str(stamp).isdigit():
            return False
        if abs((now or time.time()) - int(stamp)) > self.TOLERANCE:
            return False
        secret = self.webhook_secret.removeprefix("whsec_")
        try:
            key = base64.b64decode(secret)
        except ValueError:
            return False
        signed = f"{webhook_id}.{stamp}.".encode() + raw
        expected = base64.b64encode(hmac.new(key, signed, hashlib.sha256).digest()).decode()
        given = [part.split(",", 1)[1] for part in header.split() if part.startswith("v1,")]
        return any(hmac.compare_digest(expected, signature) for signature in given)


class Razorpay(NoPayments):
    name = "razorpay"
    API = "https://api.razorpay.com/v1"

    def __init__(self, key_id, key_secret, webhook_secret):
        if not key_id or not key_secret:
            raise SystemExit("NAAV_PAYMENTS=razorpay needs NAAV_RAZORPAY_KEY_ID and _KEY_SECRET")
        self.key_id = key_id
        self.key_secret = key_secret
        self.webhook_secret = webhook_secret

    def create_order(self, amount_minor, currency, receipt, context):
        auth = base64.b64encode(f"{self.key_id}:{self.key_secret}".encode()).decode()
        request = urllib.request.Request(
            f"{self.API}/orders",
            data=json.dumps(
                {"amount": amount_minor, "currency": currency, "receipt": receipt}
            ).encode(),
            headers={"Authorization": f"Basic {auth}", "Content-Type": "application/json"},
        )
        return {"id": http(request, "Razorpay order")["id"]}

    def confirm(self, order_id, body):
        payment_id = str(body.get("paymentId", ""))
        if self.verify_checkout(order_id, payment_id, body.get("signature", "")):
            return payment_id
        return None

    def verify_checkout(self, order_id, payment_id, signature):
        # https://razorpay.com/docs/payments/server-integration/python/payment-gateway/build-integration/
        expected = hmac.new(
            self.key_secret.encode(), f"{order_id}|{payment_id}".encode(), hashlib.sha256
        ).hexdigest()
        return hmac.compare_digest(expected, str(signature))

    def verify_webhook(self, body, signature):
        if not self.webhook_secret:
            return False
        expected = hmac.new(self.webhook_secret.encode(), body, hashlib.sha256).hexdigest()
        return hmac.compare_digest(expected, str(signature or ""))

    def webhook(self, raw, headers):
        if not self.verify_webhook(raw, headers.get("X-Razorpay-Signature")):
            raise ApiError(400, "bad_signature", "webhook signature mismatch")
        event = json.loads(raw)
        if event.get("event") not in ("order.paid", "payment.captured"):
            return []
        payload = event.get("payload", {})
        payment = payload.get("payment", {}).get("entity", {})
        order_id = payload.get("order", {}).get("entity", {}).get("id") or payment.get("order_id")
        return [(order_id, payment.get("id", ""))] if order_id else []

    def public(self):
        return {"provider": self.name, "keyId": self.key_id}


def build(config):
    kind = config["payments"]
    if kind == "dodo":
        return Dodo(
            config["dodo_api_key"],
            config["dodo_webhook_secret"],
            config["dodo_product_id"],
            config["dodo_mode"],
        )
    if kind == "stripe":
        return Stripe(config["stripe_secret_key"], config["stripe_webhook_secret"])
    if kind == "razorpay":
        return Razorpay(
            config["razorpay_key_id"],
            config["razorpay_key_secret"],
            config["razorpay_webhook_secret"],
        )
    if kind == "fake":
        return FakePayments()
    return NoPayments()
