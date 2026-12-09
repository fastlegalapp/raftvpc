"""Credit top-ups. Razorpay for real money; 'fake' pays every order at once (development)."""

import base64
import hashlib
import hmac
import json
import secrets
import urllib.error
import urllib.request

from .errors import ApiError


class NoPayments:
    name = "none"

    def create_order(self, amount_minor, currency, receipt):
        raise ApiError(
            503, "payments_off", "online payments are not set up; ask the admin for credit"
        )

    def public(self):
        return {"provider": self.name}


class FakePayments:
    """Development only: the order is immediately payable without money."""

    name = "fake"

    def create_order(self, amount_minor, currency, receipt):
        return {"id": f"order_fake_{secrets.token_hex(6)}"}

    def verify_checkout(self, order_id, payment_id, signature):
        return signature == "fake"

    def public(self):
        return {"provider": self.name}


class Razorpay:
    name = "razorpay"
    API = "https://api.razorpay.com/v1"

    def __init__(self, key_id, key_secret, webhook_secret):
        if not key_id or not key_secret:
            raise SystemExit("NAAV_PAYMENTS=razorpay needs NAAV_RAZORPAY_KEY_ID and _KEY_SECRET")
        self.key_id = key_id
        self.key_secret = key_secret
        self.webhook_secret = webhook_secret

    def create_order(self, amount_minor, currency, receipt):
        auth = base64.b64encode(f"{self.key_id}:{self.key_secret}".encode()).decode()
        request = urllib.request.Request(
            f"{self.API}/orders",
            data=json.dumps(
                {"amount": amount_minor, "currency": currency, "receipt": receipt}
            ).encode(),
            headers={"Authorization": f"Basic {auth}", "Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                return json.loads(response.read())
        except urllib.error.URLError as error:
            raise ApiError(502, "payment_provider", f"Razorpay order failed: {error}")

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

    def public(self):
        return {"provider": self.name, "keyId": self.key_id}


def build(config):
    kind = config["payments"]
    if kind == "razorpay":
        return Razorpay(
            config["razorpay_key_id"],
            config["razorpay_key_secret"],
            config["razorpay_webhook_secret"],
        )
    if kind == "fake":
        return FakePayments()
    return NoPayments()
