# SPDX-License-Identifier: AGPL-3.0-or-later
"""Shared SMTP email sending for OpenLEG."""

import logging
import os
import re
import smtplib
import ssl
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from enum import Enum

logger = logging.getLogger(__name__)

SMTP_HOST = os.getenv("SMTP_HOST", "smtp.example.com")
SMTP_PORT = int(os.getenv("SMTP_PORT", "587"))
SMTP_USER = os.getenv("SMTP_USER", "")
SMTP_PASSWORD = os.getenv("SMTP_PASSWORD", "")
FROM_EMAIL = os.getenv("FROM_EMAIL", "noreply@example.com")
EMAIL_ENABLED = bool(SMTP_USER and SMTP_PASSWORD)
SMTP_TIMEOUT_SECONDS = 10


class SendOutcome(Enum):
    ACCEPTED = "accepted"
    FAILED = "failed"
    AMBIGUOUS = "ambiguous"


class _DeliverySMTP(smtplib.SMTP):
    data_reply_missing = False

    def data(self, msg: bytes):
        self.putcmd("data")
        code, reply = self.getreply()
        if code != 354:
            raise smtplib.SMTPDataError(code, reply)

        # send_message supplies CRLF-delimited bytes. Escape leading dots
        # before appending the SMTP end-of-data line.
        body = re.sub(rb"(?m)^\.", b"..", msg)
        if not body.endswith(b"\r\n"):
            body += b"\r\n"
        self.data_reply_missing = True
        self.send(body + b".\r\n")
        code, reply = self.getreply()
        self.data_reply_missing = code != 250 and not 400 <= code <= 599
        return code, reply


def send_email(
    to_email,
    subject,
    body,
    html=False,
    from_email=None,
    *,
    private=False,
    detailed=False,
):
    """Send one message, with an opt-in outcome for callers that manage retries."""
    outcome = _send_email(to_email, subject, body, html, from_email, private)
    return outcome if detailed else outcome is SendOutcome.ACCEPTED


def _send_email(to_email, subject, body, html, from_email, private):
    if os.environ.get("OPENLEG_SANDBOX_WORKER") == "1":
        from sandbox_mail import capture

        return (
            SendOutcome.ACCEPTED
            if capture(to_email, subject, body)
            else SendOutcome.FAILED
        )
    recipient_label = "[private recipient]" if private else to_email
    if not EMAIL_ENABLED:
        logger.info(f"[EMAIL] (dev) Would send to {recipient_label}: {subject}")
        return SendOutcome.ACCEPTED

    server = None
    accepted = False
    try:
        sender = from_email or FROM_EMAIL
        msg = MIMEMultipart()
        msg["From"] = sender
        msg["To"] = to_email
        msg["Subject"] = subject
        msg.attach(MIMEText(body, "html" if html else "plain", "utf-8"))
        server = _DeliverySMTP(SMTP_HOST, SMTP_PORT, timeout=SMTP_TIMEOUT_SECONDS)
        with server:
            server.starttls(context=ssl.create_default_context())
            server.login(SMTP_USER, SMTP_PASSWORD)
            server.send_message(msg)
            accepted = True
    except Exception as e:
        # SMTP replies can echo credentials, addresses or message content.
        code = getattr(e, "smtp_code", None)
        error = type(e).__name__ + (f" ({code})" if isinstance(code, int) else "")
        if accepted:
            logger.warning(f"[EMAIL] SMTP cleanup failed after acceptance: {error}")
            return SendOutcome.ACCEPTED
        if server is not None and server.data_reply_missing:
            logger.warning(
                f"[EMAIL] No final DATA reply for {recipient_label}: {error}"
            )
            return SendOutcome.AMBIGUOUS
        logger.error(f"[EMAIL] Failed to send to {recipient_label}: {error}")
        return SendOutcome.FAILED

    logger.info(f"[EMAIL] Sent to {recipient_label}: {subject}")
    return SendOutcome.ACCEPTED
