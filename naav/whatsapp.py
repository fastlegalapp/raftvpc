"""WhatsApp alerts for the admin through a Whatomate server.

Business-initiated WhatsApp messages need an approved template. Create one in
Whatomate with a single body variable ({{1}}), for example "Naav: {{1}}", and
set NAAV_WHATOMATE_TEMPLATE to its name.
"""

import json
import re
import sys
import threading
import urllib.error
import urllib.request


class Alerts:
    def __init__(self, config):
        self.config = config
        self.sent = []  # kept for tests

    @property
    def enabled(self):
        config = self.config
        return all(
            config.get(name)
            for name in ("whatomate_url", "whatomate_key", "whatomate_template", "admin_whatsapp")
        )

    def admin(self, text):
        """Tell the admin something happened. Never blocks or fails the caller."""
        if not self.enabled:
            return
        self.sent.append(text)
        threading.Thread(target=self.deliver, args=(text,), daemon=True).start()

    def request(self, text):
        # https://github.com/shridarpatil/whatomate: POST /api/messages/template
        phone = re.sub(r"\D", "", self.config["admin_whatsapp"])
        body = {
            "phone_number": phone,
            "template_name": self.config["whatomate_template"],
            "template_params": {"1": text[:900]},
        }
        return urllib.request.Request(
            self.config["whatomate_url"] + "/api/messages/template",
            data=json.dumps(body).encode(),
            headers={"X-API-Key": self.config["whatomate_key"], "Content-Type": "application/json"},
        )

    def deliver(self, text):
        try:
            with urllib.request.urlopen(self.request(text), timeout=20) as response:
                answer = json.loads(response.read() or b"{}")
            if answer.get("status") == "error":
                raise RuntimeError(answer.get("message"))
        except (OSError, ValueError, RuntimeError, urllib.error.HTTPError) as error:
            sys.stderr.write(f"[whatsapp] alert failed: {error}\n")
