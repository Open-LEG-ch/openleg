# SPDX-License-Identifier: AGPL-3.0-or-later
"""The AgentMail sender seam and the thread event, without calling the provider."""

from types import SimpleNamespace

import pytest
import requests

import agentmail_event
import agentmail_sender


class _Response(SimpleNamespace):
    def json(self):
        if isinstance(self.body, Exception):
            raise self.body
        return self.body


@pytest.fixture
def posts(monkeypatch):
    calls = []
    reply = {"response": _Response(ok=True, status_code=200, body={})}

    def post(url, **kwargs):
        calls.append({"url": url, **kwargs})
        if isinstance(reply["response"], Exception):
            raise reply["response"]
        return reply["response"]

    monkeypatch.setattr(agentmail_sender.requests, "post", post)
    return SimpleNamespace(calls=calls, reply=reply)


def _sender():
    return agentmail_sender.AgentMailSender(
        "key-123", "team@mail.example.ch", api_base="https://agentmail.test/v0/"
    )


def test_send_starts_a_thread_from_the_configured_inbox(posts):
    posts.reply["response"] = _Response(
        ok=True, status_code=200, body={"message_id": "m1", "thread_id": "t1"}
    )

    sent = _sender().send(to="a@example.ch", subject="S", text="T")

    assert sent == agentmail_sender.SentMessage("m1", "t1")
    (call,) = posts.calls
    assert call["url"] == (
        "https://agentmail.test/v0/inboxes/team%40mail.example.ch/messages/send"
    )
    assert call["json"] == {"to": ["a@example.ch"], "subject": "S", "text": "T"}
    assert call["headers"] == {"Authorization": "Bearer key-123"}
    assert call["timeout"] == agentmail_sender.TIMEOUT_SECONDS


def test_reply_answers_the_given_message(posts):
    posts.reply["response"] = _Response(
        ok=True, status_code=200, body={"message_id": "m2", "thread_id": "t1"}
    )

    sent = _sender().reply(message_id="<m1@x>", to="a@example.ch", text="Antwort")

    assert sent.thread_id == "t1"
    assert posts.calls[0]["url"].endswith("/messages/%3Cm1%40x%3E/reply")
    # The stored address, never the provider default or an inbound Reply-To.
    assert posts.calls[0]["json"] == {"to": ["a@example.ch"], "text": "Antwort"}


def test_send_passes_an_idempotency_key_header(posts):
    posts.reply["response"] = _Response(
        ok=True, status_code=200, body={"message_id": "m1", "thread_id": "t1"}
    )

    _sender().send(to="a@example.ch", subject="S", text="T", idempotency_key="k-1")

    assert posts.calls[0]["headers"] == {
        "Authorization": "Bearer key-123",
        "Idempotency-Key": "k-1",
    }


@pytest.mark.parametrize(
    "response",
    [
        _Response(ok=False, status_code=500, body={}),
        _Response(ok=True, status_code=200, body=ValueError("not json")),
        _Response(ok=True, status_code=200, body={"message_id": "m"}),
        requests.ConnectionError("down"),
    ],
)
def test_provider_failures_raise_one_error(posts, response):
    posts.reply["response"] = response
    with pytest.raises(agentmail_sender.AgentMailSendError) as raised:
        _sender().send(to="a@example.ch", subject="S", text="T")
    assert "key-123" not in str(raised.value)


def test_sender_needs_both_key_and_inbox(monkeypatch):
    monkeypatch.delenv("AGENTMAIL_INBOX_ID", raising=False)
    monkeypatch.setenv("AGENTMAIL_API_KEY", "key")
    assert agentmail_sender.from_environment() is None
    monkeypatch.setenv("AGENTMAIL_INBOX_ID", "team@mail.example.ch")
    monkeypatch.delenv("AGENTMAIL_API_KEY")
    assert agentmail_sender.from_environment() is None
    monkeypatch.setenv("AGENTMAIL_API_KEY", "key")
    assert isinstance(
        agentmail_sender.from_environment(), agentmail_sender.AgentMailSender
    )


def test_thread_event_adds_only_a_capped_body_and_the_snapshot_drops_it():
    long_text = "z" * (agentmail_event.BODY_MAX_CHARS + 10)
    payload = {
        "event_type": "message.received",
        "message": {"thread_id": "t1", "text": long_text, "extracted_text": "Neu"},
    }

    event = agentmail_event.build_thread_event(payload)

    assert set(event) - set(agentmail_event.build_event(payload)) == {"body_text"}
    assert event["body_text"] == "Neu"
    assert agentmail_event.snapshot_payload(event) == agentmail_event.build_event(
        payload
    )
    del payload["message"]["extracted_text"]
    assert (
        agentmail_event.build_thread_event(payload)["body_text"]
        == (long_text[: agentmail_event.BODY_MAX_CHARS])
    )
    assert agentmail_event.build_thread_event("garbage")["body_text"] == ""
