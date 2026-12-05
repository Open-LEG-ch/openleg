# SPDX-License-Identifier: AGPL-3.0-or-later
"""Shared SMTP email sending for OpenLEG."""

import logging
import os
import smtplib
import ssl
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

logger = logging.getLogger(__name__)

SMTP_HOST = os.getenv("SMTP_HOST", "smtp.example.com")
SMTP_PORT = int(os.getenv("SMTP_PORT", "587"))
SMTP_USER = os.getenv("SMTP_USER", "")
SMTP_PASSWORD = os.getenv("SMTP_PASSWORD", "")
FROM_EMAIL = os.getenv("FROM_EMAIL", "noreply@example.com")
EMAIL_ENABLED = bool(SMTP_USER and SMTP_PASSWORD)
SMTP_TIMEOUT_SECONDS = 10


def send_email(to_email, subject, body, html=False, from_email=None, *, private=False):
    if os.environ.get("OPENLEG_SANDBOX_WORKER") == "1":
        from sandbox_mail import capture

        return capture(to_email, subject, body)
    recipient_label = "[private recipient]" if private else to_email
    if not EMAIL_ENABLED:
        logger.info(f"[EMAIL] (dev) Would send to {recipient_label}: {subject}")
        return True
    try:
        sender = from_email or FROM_EMAIL
        msg = MIMEMultipart()
        msg["From"] = sender
        msg["To"] = to_email
        msg["Subject"] = subject
        msg.attach(MIMEText(body, "html" if html else "plain", "utf-8"))
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=SMTP_TIMEOUT_SECONDS) as server:
            server.starttls(context=ssl.create_default_context())
            server.login(SMTP_USER, SMTP_PASSWORD)
            server.send_message(msg)
        logger.info(f"[EMAIL] Sent to {recipient_label}: {subject}")
        return True
    except Exception as e:
        # SMTP replies can echo credentials, addresses or message content.
        # Log only the exception class and the numeric SMTP status.
        code = getattr(e, "smtp_code", None)
        error = type(e).__name__ + (f" ({code})" if isinstance(code, int) else "")
        logger.error(f"[EMAIL] Failed to send to {recipient_label}: {error}")
        return False
