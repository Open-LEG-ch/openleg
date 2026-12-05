# SPDX-License-Identifier: AGPL-3.0-or-later
"""Drain the cron mail queue explicitly from mail-delivery tests."""

from contextlib import contextmanager

from store import email_queue


def process_mail(client):
    client.application.config["CRON_SECRET"] = "mail-test"
    response = client.post(
        "/api/cron/process-emails",
        headers={"X-Cron-Secret": "mail-test"},
        base_url="https://localhost",
    )
    assert response.status_code == 200
    return response.json


def fake_queue(monkeypatch):
    """Keep unit route tests offline when their account store is already stubbed."""
    pending = []
    monkeypatch.setattr(
        email_queue,
        "schedule_public_email",
        lambda purpose, email, payload, *, source: pending.append(
            {
                "id": len(pending) + 1,
                "template_key": purpose,
                "email": email,
                "public_payload": payload,
                "retry_count": 0,
                "public_dispatch_claimed": False,
            }
        ),
    )

    @contextmanager
    def get_pending():
        yield pending.copy()
        pending.clear()

    monkeypatch.setattr(email_queue, "pending_public_emails", get_pending)
    monkeypatch.setattr(email_queue, "claim_public_dispatch", lambda _id: None)
    monkeypatch.setattr(email_queue, "finish_public_email", lambda _id, _status: None)
    return pending
