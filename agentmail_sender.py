# SPDX-License-Identifier: AGPL-3.0-or-later
"""Outbound AgentMail: the only code that calls the AgentMail API.

The sender sends a new message or a reply from the configured inbox and
returns the provider's message and thread identifiers. It also reads one
inbox message when a webhook left out a large body. ``init_app`` installs
one sender per Flask app when ``AGENTMAIL_API_KEY`` and ``AGENTMAIL_INBOX_ID``
are set. Without them, ``current()`` returns None and every feature that
needs outbound mail stays switched off. Tests install a recording fake under
the same extension key, so no test calls the provider.
"""

import os
from dataclasses import dataclass
from urllib.parse import quote

import requests
from flask import current_app

EXTENSION = "agentmail_sender"
DEFAULT_API_BASE = "https://api.agentmail.to/v0"
TIMEOUT_SECONDS = 15


class AgentMailSendError(RuntimeError):
    """The provider did not accept the request."""


@dataclass(frozen=True)
class SentMessage:
    message_id: str
    thread_id: str


class AgentMailSender:
    """Send and reply through one AgentMail inbox."""

    def __init__(self, api_key, inbox_id, *, api_base=DEFAULT_API_BASE):
        self._api_key = api_key
        self._inbox_url = api_base.rstrip("/") + "/inboxes/" + quote(inbox_id, safe="")

    def send(self, *, to, subject, text, idempotency_key=None):
        """Start a new thread with one plain-text message.

        A retry with the same ``idempotency_key`` returns the first send's
        identifiers instead of sending a second message.
        """
        return self._post(
            "/messages/send",
            {"to": [to], "subject": subject, "text": text},
            idempotency_key=idempotency_key,
        )

    def reply(self, *, message_id, to, text, idempotency_key=None):
        """Answer a message inside its existing thread.

        ``to`` is explicit: the provider default could address the sending
        inbox itself or follow a Reply-To header from an inbound message.
        A retry with the same ``idempotency_key`` returns the first reply's
        identifiers instead of sending a second message.
        """
        return self._post(
            "/messages/" + quote(message_id, safe="") + "/reply",
            {"to": [to], "text": text},
            idempotency_key=idempotency_key,
        )

    def get_message(self, message_id):
        """Read one inbox message, including a body the webhook left out."""
        try:
            response = requests.get(
                self._inbox_url + "/messages/" + quote(message_id, safe=""),
                headers={"Authorization": f"Bearer {self._api_key}"},
                timeout=TIMEOUT_SECONDS,
            )
        except requests.RequestException:
            raise AgentMailSendError("AgentMail request failed") from None
        if not response.ok:
            raise AgentMailSendError(f"AgentMail answered {response.status_code}")
        try:
            body = response.json()
        except ValueError:
            raise AgentMailSendError("AgentMail answered without JSON") from None
        if not isinstance(body, dict):
            raise AgentMailSendError("AgentMail answered without a message")
        return body

    def _post(self, path, payload, *, idempotency_key=None):
        headers = {"Authorization": f"Bearer {self._api_key}"}
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        try:
            response = requests.post(
                self._inbox_url + path,
                json=payload,
                headers=headers,
                timeout=TIMEOUT_SECONDS,
            )
        except requests.RequestException:
            raise AgentMailSendError("AgentMail request failed") from None
        if not response.ok:
            raise AgentMailSendError(f"AgentMail answered {response.status_code}")
        try:
            body = response.json()
        except ValueError:
            raise AgentMailSendError("AgentMail answered without JSON") from None
        message_id = body.get("message_id") if isinstance(body, dict) else None
        thread_id = body.get("thread_id") if isinstance(body, dict) else None
        if not isinstance(message_id, str) or not isinstance(thread_id, str):
            raise AgentMailSendError("AgentMail answered without identifiers")
        return SentMessage(message_id=message_id, thread_id=thread_id)


def from_environment():
    """Build the sender from the environment, or None when unconfigured."""
    api_key = os.getenv("AGENTMAIL_API_KEY", "").strip()
    inbox_id = os.getenv("AGENTMAIL_INBOX_ID", "").strip()
    if not api_key or not inbox_id:
        return None
    api_base = os.getenv("AGENTMAIL_API_BASE", "").strip() or DEFAULT_API_BASE
    return AgentMailSender(api_key, inbox_id, api_base=api_base)


def init_app(app):
    app.extensions[EXTENSION] = from_environment()


def current():
    """Return the app's sender, or None when outbound mail is not configured."""
    return current_app.extensions.get(EXTENSION)
