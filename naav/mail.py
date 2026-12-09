"""Outgoing email through ZeptoMail's API or SMTP. Without either, messages go to the server log."""

import json
import smtplib
import sys
import threading
import urllib.error
import urllib.request
from email.message import EmailMessage
from email.utils import parseaddr


class Mailer:
    def __init__(self, config):
        self.config = config
        self.sent = []  # kept for tests and the log mailer

    def send(self, to, subject, text):
        self.sent.append({"to": to, "subject": subject, "text": text})
        if self.config.get("zeptomail_token"):
            target = self.zeptomail
        elif self.config["smtp_host"]:
            target = self.smtp
        else:
            sys.stderr.write(f"[mail] to={to} subject={subject!r}\n{text}\n")
            return
        # Do not hold the request open on a slow mail service.
        threading.Thread(target=self.deliver, args=(target, to, subject, text), daemon=True).start()

    def deliver(self, target, to, subject, text):
        try:
            target(to, subject, text)
        except Exception as error:  # noqa: BLE001
            sys.stderr.write(f"[mail] delivery to {to} failed: {error}\n")

    def zeptomail_request(self, to, subject, text):
        # https://www.zoho.com/zeptomail/help/api/email-sending.html
        name, address = parseaddr(self.config["smtp_from"])
        token = self.config["zeptomail_token"].strip()
        if not token.startswith("Zoho-enczapikey"):
            token = f"Zoho-enczapikey {token}"
        body = {
            "from": {"address": address, "name": name or "Naav"},
            "to": [{"email_address": {"address": to}}],
            "subject": subject,
            "textbody": text,
        }
        return urllib.request.Request(
            self.config["zeptomail_url"],
            data=json.dumps(body).encode(),
            headers={
                "Authorization": token,
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
        )

    def zeptomail(self, to, subject, text):
        try:
            with urllib.request.urlopen(self.zeptomail_request(to, subject, text), timeout=30):
                pass
        except urllib.error.HTTPError as error:
            detail = error.read().decode(errors="replace")[:300]
            raise RuntimeError(f"ZeptoMail answered {error.code}: {detail}") from None

    def smtp(self, to, subject, text):
        message = EmailMessage()
        message["From"] = self.config["smtp_from"]
        message["To"] = to
        message["Subject"] = subject
        message.set_content(text)
        with smtplib.SMTP(self.config["smtp_host"], self.config["smtp_port"], timeout=30) as smtp:
            smtp.starttls()
            if self.config["smtp_user"]:
                smtp.login(self.config["smtp_user"], self.config["smtp_password"])
            smtp.send_message(message)
