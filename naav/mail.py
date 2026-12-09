"""Outgoing email. Without SMTP settings, messages go to the server log."""

import smtplib
import sys
import threading
from email.message import EmailMessage


class Mailer:
    def __init__(self, config):
        self.config = config
        self.sent = []  # kept for tests and the log mailer

    def send(self, to, subject, text):
        self.sent.append({"to": to, "subject": subject, "text": text})
        if not self.config["smtp_host"]:
            sys.stderr.write(f"[mail] to={to} subject={subject!r}\n{text}\n")
            return
        message = EmailMessage()
        message["From"] = self.config["smtp_from"]
        message["To"] = to
        message["Subject"] = subject
        message.set_content(text)
        # Do not hold the request open on a slow mail server.
        threading.Thread(target=self.deliver, args=(message,), daemon=True).start()

    def deliver(self, message):
        try:
            with smtplib.SMTP(
                self.config["smtp_host"], self.config["smtp_port"], timeout=30
            ) as smtp:
                smtp.starttls()
                if self.config["smtp_user"]:
                    smtp.login(self.config["smtp_user"], self.config["smtp_password"])
                smtp.send_message(message)
        except Exception as error:  # noqa: BLE001
            sys.stderr.write(f"[mail] delivery to {message['To']} failed: {error}\n")
