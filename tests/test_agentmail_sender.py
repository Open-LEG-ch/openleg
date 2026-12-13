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


def test_reply_passes_an_idempotency_key_header(posts):
    posts.reply["response"] = _Response(
        ok=True, status_code=200, body={"message_id": "m2", "thread_id": "t1"}
    )

    _sender().reply(message_id="m1", to="a@example.ch", text="T", idempotency_key="k-2")

    assert posts.calls[0]["headers"] == {
        "Authorization": "Bearer key-123",
        "Idempotency-Key": "k-2",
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
    assert agentmail_event.build_thread_event("garbage")["body_text"] is None


def test_get_message_reads_one_message_from_the_inbox(monkeypatch):
    calls = []

    def get(url, **kwargs):
        calls.append({"url": url, **kwargs})
        return _Response(ok=True, status_code=200, body={"text": "Voll"})

    monkeypatch.setattr(agentmail_sender.requests, "get", get)

    message = _sender().get_message("<m1@x>")

    assert message == {"text": "Voll"}
    (call,) = calls
    assert call["url"] == (
        "https://agentmail.test/v0/inboxes/team%40mail.example.ch/messages/%3Cm1%40x%3E"
    )
    assert call["headers"] == {"Authorization": "Bearer key-123"}
    assert call["timeout"] == agentmail_sender.TIMEOUT_SECONDS


def test_an_omitted_body_is_none_and_html_becomes_text():
    omitted = {
        "event_type": "message.received",
        "message": {"thread_id": "t1", "body_url": "https://files.example/b"},
    }
    assert agentmail_event.build_thread_event(omitted)["body_text"] is None

    html_only = {
        "event_type": "message.received",
        "message": {
            "html": "<style>p{}</style><p>Hallo &amp; <b>Welt</b></p><p>Zwei</p>"
        },
    }
    assert agentmail_event.build_thread_event(html_only)["body_text"] == (
        "Hallo & Welt\nZwei"
    )
    assert agentmail_event.body_text({"extracted_html": "<div>Neu</div>"}) == "Neu"


def test_html_truncated_before_any_visible_text_counts_as_unavailable():
    image = '<img src="data:image/png;base64,' + "A" * agentmail_event.HTML_MAX_CHARS
    message = {"html": "<p>" + image + '"><p>Antwort</p>'}

    assert agentmail_event.body_text(message) is None
