# SPDX-License-Identifier: AGPL-3.0-or-later
"""Contact cases through Flask, real PostgreSQL and a recording AgentMail fake."""

import contextlib
import datetime
import html
import json
import re
import secrets
from types import SimpleNamespace

import pytest
from flask import has_request_context
from redis.exceptions import ConnectionError

import agentmail_sender
import contact_cases
from store import contact_case
from tests import security_review_fixtures
from tests import test_interest_postgres as interest_postgres_tests

app_module = security_review_fixtures.app_module
interest_database = interest_postgres_tests.interest_database

pytestmark = pytest.mark.integration

FORM = "/kontakt/vnb-prozess"
ADMIN_TOKEN = "synthetic-admin-credential"
INTERNAL_TOKEN = "synthetic-internal-credential"
WEBHOOK_SECRET = "whsec_" + "B" * 43 + "="
SUBMITTER = "prozess@vnb.example.ch"


class RecordingSender:
    """Deterministic thread identifiers; set ``fail`` to refuse sends."""

    def __init__(self):
        self.sent = []
        self.replies = []
        self.fail = False
        self.during_send = None
        self.stored = {}
        self.reply_keys = {}
        self._count = 0

    def _next(self):
        if self.fail:
            raise agentmail_sender.AgentMailSendError("refused by the fake")
        self._count += 1
        return self._count

    def send(self, *, to, subject, text, idempotency_key=None):
        if self.during_send is not None:
            hook, self.during_send = self.during_send, None
            hook()
        number = self._next()
        self.sent.append(
            {
                "to": to,
                "subject": subject,
                "text": text,
                "idempotency_key": idempotency_key,
            }
        )
        return agentmail_sender.SentMessage(f"msg-{number}", f"thread-{number}")

    def reply(self, *, message_id, to, text, idempotency_key=None):
        """Like the provider, a repeated key returns the first reply unsent."""
        if idempotency_key in self.reply_keys:
            return self.reply_keys[idempotency_key]
        if self.during_send is not None:
            hook, self.during_send = self.during_send, None
            hook()
        number = self._next()
        self.replies.append({"message_id": message_id, "to": to, "text": text})
        sent = agentmail_sender.SentMessage(f"reply-{number}", "thread-reply")
        if idempotency_key is not None:
            self.reply_keys[idempotency_key] = sent
        return sent

    def get_message(self, message_id):
        if message_id not in self.stored:
            raise agentmail_sender.AgentMailSendError("not found by the fake")
        return self.stored[message_id]


@pytest.fixture
def contact(app_module, interest_database, monkeypatch):
    monkeypatch.setenv("ADMIN_TOKEN", ADMIN_TOKEN)
    monkeypatch.setenv("INTERNAL_TOKEN", INTERNAL_TOKEN)
    monkeypatch.setenv("AGENTMAIL_WEBHOOK_SECRET", "")
    monkeypatch.setattr(contact_cases, "MIN_FILL_SECONDS", 0)
    sender = RecordingSender()
    web = app_module.web
    web.extensions[agentmail_sender.EXTENSION] = sender
    return SimpleNamespace(web=web, sender=sender, db=interest_database)


def _form_token(client, path=FORM):
    page = client.get(path)
    assert page.status_code == 200
    return re.search(r'name="form_token" value="([^"]+)"', page.text)[1]


def _fields(**overrides):
    return {
        "name": "Erika Muster",
        "email": SUBMITTER,
        "vnb_name": "Netz Beispiel AG",
        "filing_channel": "portal",
        "source_url": "https://netz.example.ch/leg",
        "message": "Die LEG meldet sich über unser Portal an.",
        **overrides,
    }


def _submit(client, **overrides):
    data = {"form_token": _form_token(client), "website": "", **_fields()}
    data.update(overrides)
    return client.post(FORM, data=data)


def _without_nonce(response):
    return re.sub(rb' nonce="[^"]+"', b"", response.data)


def _operator(web):
    client = web.test_client()
    response = client.post("/admin/session", headers={"X-Admin-Token": ADMIN_TOKEN})
    assert response.status_code == 302
    with client.session_transaction() as state:
        csrf = state["admin_csrf"]
    return client, csrf


def _only_case():
    cases = contact_case.list_cases()
    assert len(cases) == 1
    return cases[0]


def _inbound(thread_id, *, message_id="in-1", text="Danke, hier die Details."):
    return {
        "event_type": "message.received",
        "message": {
            "message_id": message_id,
            "thread_id": thread_id,
            "from": [SUBMITTER],
            "subject": "Re: Ihre Meldung",
            "timestamp": "2026-12-10T09:30:00Z",
            "text": text,
        },
    }


def _post_event(client, payload):
    return client.post(
        "/api/internal/agentmail",
        json=payload,
        headers={"X-Internal-Token": INTERNAL_TOKEN},
    )


# --- Public form -----------------------------------------------------------------


def test_form_shows_privacy_notice_in_german_and_french(contact):
    client = contact.web.test_client()
    german = client.get(FORM)
    assert german.status_code == 200
    assert "LEG-Prozess beschreiben oder korrigieren" in german.text
    assert "AgentMail" in german.text
    assert "12 Monate" in german.text
    assert 'href="/datenschutz#kontaktformulare"' in german.text

    french = client.get(FORM + "?lang=fr-CH")
    assert french.status_code == 200
    assert "LEG-Prozess beschreiben" not in french.text
    assert "AgentMail" in french.text
    assert "12 mois" in french.text

    privacy = client.get("/datenschutz")
    assert 'id="kontaktformulare"' in privacy.text
    assert "AgentMail" in privacy.text


def test_unknown_topic_is_not_found(contact):
    assert contact.web.test_client().get("/kontakt/unbekannt").status_code == 404


def test_valid_submission_opens_one_case_and_starts_its_thread(contact):
    client = contact.web.test_client()
    response = _submit(client)

    assert response.status_code == 200
    assert "Vielen Dank für Ihre Meldung" in response.text
    case = _only_case()
    assert case["topic"] == "vnb_process"
    assert case["status"] == "open"
    assert case["submitter_name"] == "Erika Muster"
    assert case["submitter_email"] == SUBMITTER
    assert case["locale"] == "de_CH"
    assert case["fields"] == {
        "vnb_name": "Netz Beispiel AG",
        "filing_channel": "portal",
        "source_url": "https://netz.example.ch/leg",
    }
    assert case["confirmation_state"] == "sent"
    assert case["thread_id"] == "thread-1"
    messages = contact_case.list_messages(case["id"])
    assert [(m["direction"], m["sender"], m["body"]) for m in messages] == [
        ("inbound", SUBMITTER, "Die LEG meldet sich über unser Portal an.")
    ]
    assert [mail["to"] for mail in contact.sender.sent] == [SUBMITTER]


def test_confirmation_never_contains_submitted_text(contact):
    written = {
        "name": "Name-ZX81",
        "vnb_name": "Betreiber-QW77",
        "source_url": "https://evil.example.com/phish-RT55",
        "message": "Klicken Sie hier: https://evil.example.com/phish-RT55 NACHRICHT-PL44",
    }
    _submit(contact.web.test_client(), **written)

    (mail,) = contact.sender.sent
    case = _only_case()
    combined = mail["subject"] + "\n" + mail["text"]
    for value in written.values():
        assert value not in combined
    for token in ("ZX81", "QW77", "RT55", "PL44", "evil.example.com"):
        assert token not in combined
    assert case["reference"] in mail["subject"]
    assert case["reference"] in mail["text"]
    assert "LEG-Prozess beschreiben oder korrigieren" in mail["text"]
    assert "Nächster Schritt" in mail["text"]
    assert "/datenschutz" in mail["text"]


def test_french_submission_gets_a_french_confirmation(contact):
    client = contact.web.test_client()
    token = _form_token(client, FORM + "?lang=fr-CH")
    client.post(
        FORM + "?lang=fr-CH", data={"form_token": token, "website": "", **_fields()}
    )

    case = _only_case()
    assert case["locale"] == "fr_CH"
    (mail,) = contact.sender.sent
    assert "Nächster Schritt" not in mail["text"]
    assert "lang=fr-CH" in mail["text"]


def test_invalid_submission_shows_errors_and_saves_nothing(contact):
    response = _submit(contact.web.test_client(), email="kein-mail", message="")

    assert response.status_code == 422
    assert contact_case.list_cases() == []
    assert contact.sender.sent == []


def test_each_field_error_describes_its_input(contact):
    page = _submit(contact.web.test_client(), email="kein-mail", message="").text

    for name in ("email", "message"):
        control = re.search(rf'<(?:input|textarea)[^>]*\bid="{name}"[^>]*>', page)
        assert control, name
        described = re.search(r'aria-describedby="([^"]+)"', control.group(0))
        assert described and f"{name}-error" in described.group(1).split()
        assert f'id="{name}-error"' in page


def test_failed_confirmation_keeps_the_case_and_an_admin_can_resend(contact):
    contact.sender.fail = True
    response = _submit(contact.web.test_client())

    assert response.status_code == 200
    assert "Vielen Dank für Ihre Meldung" in response.text
    case = _only_case()
    assert case["confirmation_state"] == "failed"
    assert case["confirmation_error"] == "send_failed"
    assert case["thread_id"] is None

    operator, csrf = _operator(contact.web)
    page = operator.get(f"/admin/contact-cases/{case['id']}")
    assert page.status_code == 200
    assert "send_failed" in page.text
    assert "Bestätigung erneut senden" in page.text

    contact.sender.fail = False
    resend = operator.post(
        f"/admin/contact-cases/{case['id']}/resend-confirmation",
        data={"csrf_token": csrf},
    )
    assert resend.status_code == 303
    case = contact_case.get_case(case["id"])
    assert case["confirmation_state"] == "sent"
    assert case["thread_id"] == "thread-1"
    assert len(contact.sender.sent) == 1


# --- Abuse controls ----------------------------------------------------------------


def test_honeypot_returns_the_success_page_without_case_or_mail(contact):
    client = contact.web.test_client()
    trapped = _submit(client, website="https://spam.example.com")
    assert contact_case.list_cases() == []
    assert contact.sender.sent == []

    genuine = _submit(client)
    assert trapped.status_code == genuine.status_code == 200
    assert _without_nonce(trapped) == _without_nonce(genuine)


def test_too_fast_or_unsigned_submit_returns_success_without_case_or_mail(
    contact, monkeypatch
):
    monkeypatch.setattr(contact_cases, "MIN_FILL_SECONDS", 3600)
    client = contact.web.test_client()
    fast = _submit(client)
    missing = client.post(FORM, data={"website": "", **_fields()})
    forged = _submit(client, form_token="forged.token")

    for response in (fast, missing, forged):
        assert response.status_code == 200
        assert "Vielen Dank für Ihre Meldung" in response.text
    assert contact_case.list_cases() == []
    assert contact.sender.sent == []


@pytest.fixture
def limited(interest_database, monkeypatch):
    from security_extensions import limiter

    monkeypatch.setattr(limiter, "enabled", True)
    monkeypatch.setenv("ADMIN_TOKEN", ADMIN_TOKEN)
    monkeypatch.setattr(contact_cases, "MIN_FILL_SECONDS", 0)
    web = security_review_fixtures.make_web()
    sender = RecordingSender()
    web.extensions[agentmail_sender.EXTENSION] = sender
    return SimpleNamespace(web=web, sender=sender)


def test_submits_are_rate_limited_per_client_address(limited):
    client = limited.web.test_client()
    statuses = [
        client.post(FORM, data={"website": "trap"}).status_code for _ in range(6)
    ]
    assert statuses == [200] * 5 + [429]
    other = limited.web.test_client()
    assert (
        other.post(
            FORM, data={"website": "trap"}, environ_base={"REMOTE_ADDR": "10.0.0.9"}
        ).status_code
        == 200
    )


def test_confirmation_mail_is_capped_per_recipient(limited):
    for number in range(4):
        # Separate client addresses keep the per-address submit limit apart.
        client = limited.web.test_client()
        client.post(
            FORM,
            data={
                "form_token": _form_token(client),
                "website": "",
                **_fields(message=f"Meldung {number}"),
            },
            environ_base={"REMOTE_ADDR": f"10.0.1.{number}"},
        )

    cases = contact_case.list_cases()
    assert len(cases) == 4
    states = sorted(
        (case["confirmation_state"], case["confirmation_error"]) for case in cases
    )
    assert states == [("failed", "recipient_limit")] + [("sent", None)] * 3
    assert len(limited.sender.sent) == 3


def test_resend_records_limiter_failure_without_request(limited, monkeypatch):
    import security_extensions

    def unavailable(*args):
        raise ConnectionError("storage unavailable")

    monkeypatch.setattr(security_extensions, "_reserve_mail_windows", unavailable)
    with limited.web.app_context():
        assert not has_request_context()
        case = contact_case.create_case(
            topic="vnb_process",
            submitter_name="Erika Muster",
            submitter_email=SUBMITTER,
            locale="de_CH",
            fields={},
            message="Testmeldung",
            form_nonce="resend-without-request",
        )
        result = contact_cases.resend_confirmation(case)

    assert result.outcome == contact_cases.Outcome.SEND_FAILED
    saved = contact_case.get_case(case["id"])
    assert (saved["confirmation_state"], saved["confirmation_error"]) == (
        "failed",
        "limit_unavailable",
    )
    assert limited.sender.sent == []


# --- Admin pages -----------------------------------------------------------------


def test_admin_case_pages_require_an_admin_session(contact):
    _submit(contact.web.test_client())
    case = _only_case()
    anonymous = contact.web.test_client()
    header_only = {"X-Admin-Token": ADMIN_TOKEN}

    assert anonymous.get("/admin/contact-cases").status_code == 403
    assert anonymous.get(f"/admin/contact-cases/{case['id']}").status_code == 403
    # Case pages accept only the browser session, not the machine header.
    assert anonymous.get("/admin/contact-cases", headers=header_only).status_code == 403

    operator, _csrf = _operator(contact.web)
    listing = operator.get("/admin/contact-cases")
    assert listing.status_code == 200
    assert case["reference"] in listing.text
    assert (
        operator.get("/admin/contact-cases?status=closed").text.count(case["reference"])
        == 0
    )
    detail = operator.get(f"/admin/contact-cases/{case['id']}")
    assert "Die LEG meldet sich über unser Portal an." in detail.text


def test_reply_requires_csrf_and_is_sent_in_the_case_thread(contact):
    _submit(contact.web.test_client())
    case = _only_case()
    operator, csrf = _operator(contact.web)
    path = f"/admin/contact-cases/{case['id']}/reply"

    assert operator.post(path, data={"body": "Danke"}).status_code == 403
    assert (
        operator.post(path, data={"body": "Danke", "csrf_token": "x"}).status_code
        == 403
    )
    assert contact.sender.replies == []

    response = operator.post(
        path, data={"body": "Danke für die Angaben.", "csrf_token": csrf}
    )
    assert response.status_code == 303
    assert contact.sender.replies == [
        {"message_id": "msg-1", "to": SUBMITTER, "text": "Danke für die Angaben."}
    ]
    case = contact_case.get_case(case["id"])
    assert case["status"] == "answered"
    outbound = contact_case.list_messages(case["id"])[-1]
    assert (outbound["direction"], outbound["body"]) == (
        "outbound",
        "Danke für die Angaben.",
    )


def test_a_failed_reply_changes_nothing(contact):
    _submit(contact.web.test_client())
    case = _only_case()
    operator, csrf = _operator(contact.web)
    contact.sender.fail = True

    response = operator.post(
        f"/admin/contact-cases/{case['id']}/reply",
        data={"body": "Danke", "csrf_token": csrf},
    )
    assert response.status_code == 503
    assert contact_case.get_case(case["id"])["status"] == "open"
    assert len(contact_case.list_messages(case["id"])) == 1


def _fail_logging_once(monkeypatch):
    record_reply = contact_case.record_reply
    calls = []

    def record_reply_once_unavailable(*args, **kwargs):
        calls.append(None)
        if len(calls) == 1:
            raise contact_case.ContactCaseStoreError("Contact case storage unavailable")
        return record_reply(*args, **kwargs)

    monkeypatch.setattr(contact_case, "record_reply", record_reply_once_unavailable)


def _outbound(case_id):
    return [
        message["body"]
        for message in contact_case.list_messages(case_id)
        if message["direction"] == "outbound"
    ]


def test_a_reply_retried_after_logging_failed_reaches_the_submitter_once(
    contact, monkeypatch
):
    _submit(contact.web.test_client())
    case = _only_case()
    operator, csrf = _operator(contact.web)
    path = f"/admin/contact-cases/{case['id']}/reply"
    _fail_logging_once(monkeypatch)

    first = operator.post(path, data={"body": "Danke", "csrf_token": csrf})
    retry = operator.post(path, data={"body": "Danke", "csrf_token": csrf})

    assert (first.status_code, retry.status_code) == (503, 303)
    assert [mail["text"] for mail in contact.sender.replies] == ["Danke"]
    assert _outbound(case["id"]) == ["Danke"]
    assert contact_case.get_case(case["id"])["status"] == "answered"


@pytest.mark.parametrize("reloaded", [True, False])
def test_a_reply_retried_after_the_thread_moved_on_is_still_sent_once(
    contact, monkeypatch, reloaded
):
    client = contact.web.test_client()
    _submit(client)
    case = _only_case()
    operator, csrf = _operator(contact.web)
    path = f"/admin/contact-cases/{case['id']}/reply"
    _fail_logging_once(monkeypatch)
    operator.post(path, data={"body": "Danke", "csrf_token": csrf})
    _post_event(client, _inbound("thread-1", message_id="in-later"))
    retry = {"body": "Danke", "csrf_token": csrf}
    if reloaded:
        page = operator.get(f"/admin/contact-cases/{case['id']}")
        retry["answers"] = re.search(r'name="answers" value="(\d+)"', page.text)[1]

    assert operator.post(path, data=retry).status_code == 303

    assert contact.sender.replies == [
        {"message_id": "msg-1", "to": SUBMITTER, "text": "Danke"}
    ]
    assert _outbound(case["id"]) == ["Danke"]
    # The retry answers only what the first attempt answered.
    assert contact_case.get_case(case["id"])["status"] == "open"


def _answers(operator, case_id):
    page = operator.get(f"/admin/contact-cases/{case_id}")
    return re.search(r'name="answers" value="(\d+)"', page.text)[1]


@pytest.mark.parametrize("retry_from", ["same form", "reloaded page", "no answers"])
def test_a_retry_after_the_reply_was_logged_reports_success_once(
    contact, monkeypatch, retry_from
):
    _submit(contact.web.test_client())
    case = _only_case()
    operator, csrf = _operator(contact.web)
    path = f"/admin/contact-cases/{case['id']}/reply"
    answers = _answers(operator, case["id"])
    record_reply = contact_case.record_reply
    calls = []

    def logged_but_unacknowledged(*args, **kwargs):
        calls.append(None)
        logged = record_reply(*args, **kwargs)
        if len(calls) == 1:
            raise contact_case.ContactCaseStoreError("Contact case storage unavailable")
        return logged

    monkeypatch.setattr(contact_case, "record_reply", logged_but_unacknowledged)
    data = {"body": "Danke", "csrf_token": csrf, "answers": answers}

    first = operator.post(path, data=data)
    if retry_from == "reloaded page":
        data["answers"] = _answers(operator, case["id"])
    elif retry_from == "no answers":
        del data["answers"]
    retry = operator.post(path, data=data)

    assert (first.status_code, retry.status_code) == (503, 303)
    assert [mail["text"] for mail in contact.sender.replies] == ["Danke"]
    assert _outbound(case["id"]) == ["Danke"]


def test_a_retry_racing_a_successful_retry_is_not_sent_again(contact, monkeypatch):
    client = contact.web.test_client()
    _submit(client)
    case = _only_case()
    operator, csrf = _operator(contact.web)
    path = f"/admin/contact-cases/{case['id']}/reply"
    _fail_logging_once(monkeypatch)
    operator.post(path, data={"body": "Danke", "csrf_token": csrf})
    _post_event(client, _inbound("thread-1", message_id="in-later"))
    # A second tab loads the page before the first tab's retry succeeds.
    second_tab = _answers(operator, case["id"])
    operator.post(path, data={"body": "Danke", "csrf_token": csrf})

    late = operator.post(
        path, data={"body": "Danke", "csrf_token": csrf, "answers": second_tab}
    )

    assert late.status_code == 303
    assert len(contact.sender.replies) == 1
    assert _outbound(case["id"]) == ["Danke"]


def test_the_same_text_answering_newer_mail_is_sent_again(contact):
    client = contact.web.test_client()
    _submit(client)
    case = _only_case()
    operator, csrf = _operator(contact.web)
    path = f"/admin/contact-cases/{case['id']}/reply"
    operator.post(path, data={"body": "Danke", "csrf_token": csrf})
    _post_event(client, _inbound("thread-1", message_id="in-later"))

    operator.post(path, data={"body": "Danke", "csrf_token": csrf})

    assert [mail["message_id"] for mail in contact.sender.replies] == [
        "msg-1",
        "in-later",
    ]
    assert _outbound(case["id"]) == ["Danke", "Danke"]
    assert contact_case.get_case(case["id"])["status"] == "answered"


def test_an_unlogged_attempt_keeps_its_target_while_the_provider_key_lives(
    contact, monkeypatch
):
    import database

    client = contact.web.test_client()
    _submit(client)
    case = _only_case()
    operator, csrf = _operator(contact.web)
    path = f"/admin/contact-cases/{case['id']}/reply"
    _fail_logging_once(monkeypatch)
    operator.post(path, data={"body": "Danke", "csrf_token": csrf})
    with database.get_connection() as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE contact_case_reply_attempts "
            "SET attempted_at = attempted_at - interval '23 hours 30 minutes'"
        )
    _post_event(client, _inbound("thread-1", message_id="in-later"))

    operator.post(path, data={"body": "Danke", "csrf_token": csrf})

    assert len(contact.sender.replies) == 1
    assert _outbound(case["id"]) == ["Danke"]


def test_the_same_text_a_day_later_is_sent_again(contact):
    import database

    _submit(contact.web.test_client())
    case = _only_case()
    operator, csrf = _operator(contact.web)
    path = f"/admin/contact-cases/{case['id']}/reply"
    operator.post(path, data={"body": "Danke", "csrf_token": csrf})
    with database.get_connection() as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE contact_case_reply_attempts "
            "SET attempted_at = attempted_at - interval '26 hours'"
        )

    operator.post(path, data={"body": "Danke", "csrf_token": csrf})

    assert len(contact.sender.replies) == 2
    assert _outbound(case["id"]) == ["Danke", "Danke"]


def _age_attempts(interval):
    import database

    with database.get_connection() as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE contact_case_reply_attempts "
            "SET attempted_at = attempted_at - %s::interval",
            (interval,),
        )


def test_an_attempt_ages_from_its_last_send_not_its_first(contact, monkeypatch):
    client = contact.web.test_client()
    _submit(client)
    case = _only_case()
    operator, csrf = _operator(contact.web)
    path = f"/admin/contact-cases/{case['id']}/reply"
    contact.sender.fail = True
    operator.post(path, data={"body": "Danke", "csrf_token": csrf})
    contact.sender.fail = False
    _age_attempts("24 hours")
    _fail_logging_once(monkeypatch)
    operator.post(path, data={"body": "Danke", "csrf_token": csrf})
    _age_attempts("2 hours")
    _post_event(client, _inbound("thread-1", message_id="in-later"))

    operator.post(path, data={"body": "Danke", "csrf_token": csrf})

    assert len(contact.sender.replies) == 1
    assert _outbound(case["id"]) == ["Danke"]


def test_another_reply_after_a_lost_acknowledgement_does_not_resend_it(
    contact, monkeypatch
):
    _submit(contact.web.test_client())
    case = _only_case()
    operator, csrf = _operator(contact.web)
    path = f"/admin/contact-cases/{case['id']}/reply"
    record_reply = contact_case.record_reply
    calls = []

    def logged_but_unacknowledged(*args, **kwargs):
        calls.append(None)
        logged = record_reply(*args, **kwargs)
        if len(calls) == 1:
            raise contact_case.ContactCaseStoreError("Contact case storage unavailable")
        return logged

    monkeypatch.setattr(contact_case, "record_reply", logged_but_unacknowledged)
    operator.post(path, data={"body": "Danke", "csrf_token": csrf})
    operator.post(path, data={"body": "Noch eine Frage", "csrf_token": csrf})

    operator.post(
        path,
        data={
            "body": "Danke",
            "csrf_token": csrf,
            "answers": _answers(operator, case["id"]),
        },
    )

    assert [mail["text"] for mail in contact.sender.replies] == [
        "Danke",
        "Noch eine Frage",
    ]
    assert _outbound(case["id"]) == ["Danke", "Noch eine Frage"]


def test_the_same_text_answers_mail_that_arrived_while_it_was_sending(contact):
    client = contact.web.test_client()
    _submit(client)
    case = _only_case()
    operator, csrf = _operator(contact.web)
    path = f"/admin/contact-cases/{case['id']}/reply"
    contact.sender.during_send = lambda: _post_event(
        client, _inbound("thread-1", message_id="in-late")
    )
    operator.post(path, data={"body": "Danke", "csrf_token": csrf})

    operator.post(
        path,
        data={
            "body": "Danke",
            "csrf_token": csrf,
            "answers": _answers(operator, case["id"]),
        },
    )

    assert len(contact.sender.replies) == 2
    assert _outbound(case["id"]) == ["Danke", "Danke"]
    assert contact_case.get_case(case["id"])["status"] == "answered"


def test_two_different_replies_to_one_case_are_both_sent(contact):
    _submit(contact.web.test_client())
    case = _only_case()
    operator, csrf = _operator(contact.web)
    path = f"/admin/contact-cases/{case['id']}/reply"
    page = operator.get(f"/admin/contact-cases/{case['id']}")
    answers = re.search(r'name="answers" value="(\d+)"', page.text)[1]

    for text in ("Danke", "Noch eine Frage"):
        operator.post(path, data={"body": text, "csrf_token": csrf, "answers": answers})

    assert [mail["text"] for mail in contact.sender.replies] == [
        "Danke",
        "Noch eine Frage",
    ]
    assert _outbound(case["id"]) == ["Danke", "Noch eine Frage"]


def test_a_reply_that_failed_before_sending_is_sent_on_retry(contact):
    _submit(contact.web.test_client())
    case = _only_case()
    operator, csrf = _operator(contact.web)
    path = f"/admin/contact-cases/{case['id']}/reply"
    contact.sender.fail = True
    assert (
        operator.post(path, data={"body": "Danke", "csrf_token": csrf}).status_code
        == 503
    )
    contact.sender.fail = False

    retry = operator.post(path, data={"body": "Danke", "csrf_token": csrf})

    assert retry.status_code == 303
    assert [mail["text"] for mail in contact.sender.replies] == ["Danke"]
    assert _outbound(case["id"]) == ["Danke"]


# --- Webhook threading -------------------------------------------------------------


def test_inbound_reply_on_a_matching_thread_reopens_the_case(contact):
    client = contact.web.test_client()
    _submit(client)
    case = _only_case()
    operator, csrf = _operator(contact.web)
    operator.post(
        f"/admin/contact-cases/{case['id']}/reply",
        data={"body": "Welches Portal?", "csrf_token": csrf},
    )
    long_text = "x" * (contact_case.MESSAGE_MAX_CHARS + 500)

    response = _post_event(client, _inbound("thread-1", text=long_text))

    assert response.status_code == 200
    case = contact_case.get_case(case["id"])
    assert case["status"] == "open"
    inbound = contact_case.list_messages(case["id"])[-1]
    assert inbound["direction"] == "inbound"
    assert inbound["sender"] == SUBMITTER
    assert inbound["body"] == "x" * contact_case.MESSAGE_MAX_CHARS
    assert inbound["occurred_at"] == datetime.datetime(
        2026, 12, 10, 9, 30, tzinfo=datetime.UTC
    )
    assert contact.db.get_ops_snapshots(limit=10) == []

    # A repeated delivery of the same provider message appends nothing.
    _post_event(client, _inbound("thread-1", text=long_text))
    assert len(contact_case.list_messages(case["id"])) == 3


def test_reply_answers_the_latest_inbound_message(contact):
    client = contact.web.test_client()
    _submit(client)
    case = _only_case()
    _post_event(client, _inbound("thread-1", message_id="in-7"))
    operator, csrf = _operator(contact.web)
    operator.post(
        f"/admin/contact-cases/{case['id']}/reply",
        data={"body": "Danke", "csrf_token": csrf},
    )
    assert contact.sender.replies[-1]["message_id"] == "in-7"


def test_inbound_reply_on_a_closed_case_is_recorded_and_reopens_it(contact):
    client = contact.web.test_client()
    _submit(client)
    case = _only_case()
    assert contact_case.close_case(case["id"])

    _post_event(client, _inbound("thread-1"))

    case = contact_case.get_case(case["id"])
    assert case["status"] == "open"
    assert case["closed_at"] is None
    assert contact_case.list_messages(case["id"])[-1]["body"] == (
        "Danke, hier die Details."
    )


def test_unknown_thread_keeps_the_preview_only_ops_snapshot(contact):
    client = contact.web.test_client()
    _submit(client)
    case = _only_case()
    long_text = "Vorschau " + "y" * 2000

    response = _post_event(client, _inbound("thread-unknown", text=long_text))

    assert response.status_code == 200
    (snapshot,) = contact.db.get_ops_snapshots(limit=10)
    assert snapshot["category"] == "lea_inbox"
    payload = snapshot["payload"]
    if isinstance(payload, str):
        payload = json.loads(payload)
    assert "body_text" not in payload
    assert payload["text_preview"] == long_text[:280]
    assert long_text[:281] not in json.dumps(snapshot, default=str)
    assert len(contact_case.list_messages(case["id"])) == 1


def _signed(body):
    from svix.webhooks import Webhook

    timestamp = datetime.datetime.now(datetime.UTC)
    return {
        "svix-id": "msg_contact",
        "svix-timestamp": str(int(timestamp.timestamp())),
        "svix-signature": Webhook(WEBHOOK_SECRET).sign(
            "msg_contact", timestamp, body.decode()
        ),
    }


def test_signed_events_thread_and_bad_signatures_are_rejected(contact, monkeypatch):
    client = contact.web.test_client()
    _submit(client)
    case = _only_case()
    monkeypatch.setenv("AGENTMAIL_WEBHOOK_SECRET", WEBHOOK_SECRET)
    body = json.dumps(_inbound("thread-1", message_id="in-signed")).encode()
    tampered = json.dumps(
        _inbound("thread-1", message_id="in-tampered", text="Gefälscht")
    ).encode()

    unsigned = client.post(
        "/api/internal/agentmail", data=body, content_type="application/json"
    )
    forged = client.post(
        "/api/internal/agentmail",
        data=tampered,
        content_type="application/json",
        headers=_signed(body),
    )
    assert unsigned.status_code == 403
    assert forged.status_code == 403
    assert len(contact_case.list_messages(case["id"])) == 1

    signed = client.post(
        "/api/internal/agentmail",
        data=body,
        content_type="application/json",
        headers=_signed(body),
    )
    assert signed.status_code == 200
    assert len(contact_case.list_messages(case["id"])) == 2


# --- Not configured ----------------------------------------------------------------


def test_without_agentmail_sending_forms_and_case_pages_are_not_found(contact):
    _submit(contact.web.test_client())
    case = _only_case()
    operator, csrf = _operator(contact.web)
    contact.web.extensions[agentmail_sender.EXTENSION] = None
    anonymous = contact.web.test_client()

    assert anonymous.get(FORM).status_code == 404
    assert anonymous.post(FORM, data=_fields()).status_code == 404
    assert operator.get("/admin/contact-cases").status_code == 404
    assert operator.get(f"/admin/contact-cases/{case['id']}").status_code == 404
    assert (
        operator.post(
            f"/admin/contact-cases/{case['id']}/reply",
            data={"body": "x", "csrf_token": csrf},
        ).status_code
        == 404
    )
    assert 'id="kontaktformulare"' not in anonymous.get("/datenschutz").text


# --- Review regressions ------------------------------------------------------------


def test_head_with_form_data_never_writes(contact):
    client = contact.web.test_client()
    data = {"form_token": _form_token(client), "website": "", **_fields()}

    response = client.open(FORM, method="HEAD", data=data)

    assert response.status_code == 200
    assert contact_case.list_cases() == []
    assert contact.sender.sent == []


def test_signed_reply_reopens_its_case_while_sending_is_off(contact):
    client = contact.web.test_client()
    _submit(client)
    case = _only_case()
    assert contact_case.close_case(case["id"])
    contact.web.extensions[agentmail_sender.EXTENSION] = None

    response = _post_event(client, _inbound("thread-1", message_id="in-off"))

    assert response.status_code == 200
    assert contact_case.get_case(case["id"])["status"] == "open"
    assert contact_case.list_messages(case["id"])[-1]["body"] == (
        "Danke, hier die Details."
    )
    assert contact.db.get_ops_snapshots(limit=10) == []


def test_overlapping_confirmation_resends_send_once(contact):
    contact.sender.fail = True
    _submit(contact.web.test_client())
    case = _only_case()
    operator, csrf = _operator(contact.web)
    path = f"/admin/contact-cases/{case['id']}/resend-confirmation"
    contact.sender.fail = False
    overlapping = []
    contact.sender.during_send = lambda: overlapping.append(
        operator.post(path, data={"csrf_token": csrf})
    )

    first = operator.post(path, data={"csrf_token": csrf})

    assert first.status_code == 303
    assert overlapping[0].status_code == 303
    assert len(contact.sender.sent) == 1
    case = contact_case.get_case(case["id"])
    assert case["confirmation_state"] == "sent"
    assert case["thread_id"] == "thread-1"


def test_confirmation_retries_reuse_one_provider_idempotency_key(contact):
    contact.sender.fail = True
    _submit(contact.web.test_client())
    case = _only_case()
    operator, csrf = _operator(contact.web)
    contact.sender.fail = False

    operator.post(
        f"/admin/contact-cases/{case['id']}/resend-confirmation",
        data={"csrf_token": csrf},
    )

    (mail,) = contact.sender.sent
    assert mail["idempotency_key"] == f"contact-case-{case['reference']}-confirmation"


def test_inbound_during_a_reply_send_stays_unanswered(contact):
    client = contact.web.test_client()
    _submit(client)
    case = _only_case()
    operator, csrf = _operator(contact.web)
    contact.sender.during_send = lambda: _post_event(
        client, _inbound("thread-1", message_id="in-late")
    )

    operator.post(
        f"/admin/contact-cases/{case['id']}/reply",
        data={"body": "Danke", "csrf_token": csrf},
    )

    case = contact_case.get_case(case["id"])
    assert case["status"] == "open"
    assert case["awaiting_since"] == datetime.datetime(
        2026, 12, 10, 9, 30, tzinfo=datetime.UTC
    )


def test_reply_from_a_stale_page_answers_only_what_the_page_showed(contact):
    client = contact.web.test_client()
    _submit(client)
    case = _only_case()
    operator, csrf = _operator(contact.web)
    page = operator.get(f"/admin/contact-cases/{case['id']}")
    answers = re.search(r'name="answers" value="(\d+)"', page.text)[1]
    _post_event(client, _inbound("thread-1", message_id="in-unread"))

    operator.post(
        f"/admin/contact-cases/{case['id']}/reply",
        data={"body": "Danke", "csrf_token": csrf, "answers": answers},
    )

    assert contact.sender.replies[-1]["message_id"] == "msg-1"
    case = contact_case.get_case(case["id"])
    assert case["status"] == "open"
    assert case["awaiting_since"] is not None


@pytest.mark.parametrize("answers", ["\u00b2", "\u0661", "abc"])
def test_a_malformed_answers_field_is_treated_as_missing(contact, answers):
    _submit(contact.web.test_client())
    case = _only_case()
    operator, csrf = _operator(contact.web)

    response = operator.post(
        f"/admin/contact-cases/{case['id']}/reply",
        data={"body": "Danke", "csrf_token": csrf, "answers": answers},
    )

    assert response.status_code < 500


@pytest.fixture
def clock(monkeypatch):
    now = SimpleNamespace(value=1_000_000.9)
    monkeypatch.setattr(contact_cases, "_clock", lambda: now.value)
    monkeypatch.setattr(contact_cases, "MIN_FILL_SECONDS", 4)
    return now


def _post_form(client, token, **overrides):
    return client.post(
        FORM, data={"form_token": token, "website": "", **_fields(**overrides)}
    )


def test_minimum_fill_time_keeps_fractions(contact, clock):
    client = contact.web.test_client()
    token = _form_token(client)
    clock.value += 3.1
    response = _post_form(client, token)

    assert response.status_code == 200
    assert contact_case.list_cases() == []
    clock.value += 1
    _post_form(client, token)
    assert len(contact_case.list_cases()) == 1


def test_form_token_is_single_use(contact, clock):
    client = contact.web.test_client()
    token = _form_token(client)
    clock.value += 5

    first = _post_form(client, token)
    replay = _post_form(client, token, message="Noch einmal")

    assert first.status_code == replay.status_code == 200
    assert "Vielen Dank für Ihre Meldung" in replay.text
    assert len(contact_case.list_cases()) == 1
    assert len(contact.sender.sent) == 1


def test_form_token_is_bound_to_the_browser_session(contact, clock):
    token = _form_token(contact.web.test_client())
    clock.value += 5

    response = _post_form(contact.web.test_client(), token)

    assert response.status_code == 200
    assert contact_case.list_cases() == []
    assert contact.sender.sent == []


def test_form_token_expires(contact, clock):
    client = contact.web.test_client()
    token = _form_token(client)
    clock.value += contact_cases.MAX_FORM_AGE_SECONDS + 1

    _post_form(client, token)

    assert contact_case.list_cases() == []


def _large_inbound(message_id):
    payload = _inbound("thread-1", message_id=message_id)
    del payload["message"]["text"]
    payload["message"]["body_url"] = "https://files.example/body"
    return payload


def test_an_omitted_large_body_is_fetched_as_capped_text(contact):
    client = contact.web.test_client()
    _submit(client)
    case = _only_case()
    contact.sender.stored["in-large"] = {
        "html": "<p>Lange Antwort</p>" + "<p>" + "w" * 70_000 + "</p>"
    }

    _post_event(client, _large_inbound("in-large"))

    body = contact_case.list_messages(case["id"])[-1]["body"]
    assert body.startswith("Lange Antwort\nwww")
    assert len(body) == contact_case.MESSAGE_MAX_CHARS
    assert contact_case.get_case(case["id"])["attention"] is None


@pytest.mark.parametrize("configured", [True, False])
def test_an_unfetchable_large_body_is_flagged_for_an_admin(contact, configured):
    client = contact.web.test_client()
    _submit(client)
    case = _only_case()
    if not configured:
        contact.web.extensions[agentmail_sender.EXTENSION] = None

    _post_event(client, _large_inbound("in-missing"))

    body = contact_case.list_messages(case["id"])[-1]["body"]
    assert body == contact_cases.BODY_UNAVAILABLE
    case = contact_case.get_case(case["id"])
    assert case["status"] == "open"
    assert case["attention"] == "body_unavailable"
    if configured:
        operator, _csrf = _operator(contact.web)
        assert "Nachrichtentext fehlt" in operator.get("/admin/contact-cases").text
        page = operator.get(f"/admin/contact-cases/{case['id']}")
        assert "Nachrichtentext fehlt" in page.text


def _wait_for_lock_waiter(timeout=10):
    import time

    import database

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with database.get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                """
                SELECT count(*) AS waiting FROM pg_stat_activity
                WHERE datname = current_database() AND wait_event_type = 'Lock'
                """
            )
            if cur.fetchone()["waiting"]:
                return
        time.sleep(0.02)
    raise AssertionError("the reply never waited for the case lock")


def test_inbound_committed_while_a_reply_waits_for_the_case_stays_unanswered(
    contact,
):
    import threading

    import database

    _submit(contact.web.test_client())
    case = _only_case()
    through = contact_case.list_messages(case["id"])[-1]["id"]
    outcome = {}

    def reply():
        outcome["recorded"] = contact_case.record_reply(
            case["id"],
            sender="OpenLEG",
            body="Danke",
            provider_message_id="reply-late",
            answered_through=through,
        )

    worker = threading.Thread(target=reply, daemon=True)
    with database.get_connection() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT id FROM contact_cases WHERE id = %s FOR UPDATE", (case["id"],)
        )
        cur.execute(
            """
            INSERT INTO contact_case_messages
                (case_id, direction, sender, body, provider_message_id, occurred_at)
            VALUES (%s, 'inbound', %s, 'Noch etwas', 'in-race',
                    '2026-12-10T09:30:00Z')
            """,
            (case["id"], SUBMITTER),
        )
        cur.execute(
            """
            UPDATE contact_cases
            SET status = 'open', attention = 'body_unavailable',
                awaiting_since = COALESCE(awaiting_since, '2026-12-10T09:30:00Z')
            WHERE id = %s
            """,
            (case["id"],),
        )
        worker.start()
        _wait_for_lock_waiter()
    worker.join(10)

    assert outcome["recorded"] is True
    case = contact_case.get_case(case["id"])
    assert case["status"] == "open"
    assert case["attention"] == "body_unavailable"
    assert case["awaiting_since"] is not None


def test_a_reply_logged_on_a_closed_case_still_moves_the_answered_boundary(contact):
    _submit(contact.web.test_client())
    case = _only_case()
    through = contact_case.list_messages(case["id"])[-1]["id"]
    # Another admin closes the case while this reply is sending.
    assert contact_case.close_case(case["id"])

    assert (
        contact_case.record_reply(
            case["id"],
            sender="OpenLEG",
            body="Danke",
            provider_message_id="reply-after-close",
            answered_through=through,
        )
        is True
    )

    case = contact_case.get_case(case["id"])
    assert case["status"] == "closed"
    assert case["answered_through_id"] == through


def test_a_reply_from_an_older_page_keeps_a_newer_answer(contact):
    client = contact.web.test_client()
    _submit(client)
    case = _only_case()
    path = f"/admin/contact-cases/{case['id']}"
    operator, csrf = _operator(contact.web)
    old = re.search(r'name="answers" value="(\d+)"', operator.get(path).text)[1]
    _post_event(client, _inbound("thread-1", message_id="in-new"))
    new = re.search(r'name="answers" value="(\d+)"', operator.get(path).text)[1]

    operator.post(
        f"{path}/reply", data={"body": "Neu", "csrf_token": csrf, "answers": new}
    )
    operator.post(
        f"{path}/reply", data={"body": "Alt", "csrf_token": csrf, "answers": old}
    )

    case = contact_case.get_case(case["id"])
    assert case["status"] == "answered"
    assert case["awaiting_since"] is None


def test_html_truncated_before_any_text_is_flagged_for_an_admin(contact):
    client = contact.web.test_client()
    _submit(client)
    case = _only_case()
    image = '<img src="data:image/png;base64,' + "A" * 1_000_000
    payload = _inbound("thread-1", message_id="in-image")
    del payload["message"]["text"]
    payload["message"]["html"] = "<p>" + image + '"><p>Antwort</p>'
    contact.sender.stored["in-image"] = {"html": payload["message"]["html"]}

    _post_event(client, payload)

    body = contact_case.list_messages(case["id"])[-1]["body"]
    assert body == contact_cases.BODY_UNAVAILABLE
    assert contact_case.get_case(case["id"])["attention"] == "body_unavailable"


def test_an_expired_form_keeps_the_draft_and_asks_to_send_again(contact, clock):
    client = contact.web.test_client()
    token = _form_token(client)
    clock.value += contact_cases.MAX_FORM_AGE_SECONDS + 1

    response = _post_form(client, token, message="Mein langer Entwurf")

    assert "Vielen Dank für Ihre Meldung" not in response.text
    assert "Das Formular ist abgelaufen" in response.text
    assert "Mein langer Entwurf" in response.text
    fresh = re.search(r'name="form_token" value="([^"]+)"', response.text)[1]
    assert fresh != token
    assert contact_case.list_cases() == []
    assert contact.sender.sent == []

    clock.value += 5
    _post_form(client, fresh, message="Mein langer Entwurf")
    assert len(contact_case.list_cases()) == 1


def test_a_consumed_token_replayed_after_expiry_stays_silent(contact, clock):
    client = contact.web.test_client()
    token = _form_token(client)
    clock.value += 5
    _post_form(client, token)
    clock.value += contact_cases.MAX_FORM_AGE_SECONDS

    replay = _post_form(client, token, message="Noch einmal")

    assert "Vielen Dank für Ihre Meldung" in replay.text
    assert len(contact_case.list_cases()) == 1
    assert len(contact.sender.sent) == 1


def _expire_browser_session(client):
    """Drop the signed session, as Flask does once it outlives its lifetime."""
    with client.session_transaction() as state:
        state.clear()


def test_an_expired_session_keeps_the_draft_and_sends_on_resubmit(contact, clock):
    client = contact.web.test_client()
    token = _form_token(client)
    clock.value += 3601
    _expire_browser_session(client)

    response = _post_form(client, token, message="Mein langer Entwurf")

    assert "Vielen Dank für Ihre Meldung" not in response.text
    assert "Das Formular ist abgelaufen" in response.text
    assert "Mein langer Entwurf" in response.text
    assert contact_case.list_cases() == []
    assert contact.sender.sent == []

    fresh = re.search(r'name="form_token" value="([^"]+)"', response.text)[1]
    clock.value += 5
    sent = _post_form(client, fresh, message="Mein langer Entwurf")
    assert "Vielen Dank für Ihre Meldung" in sent.text
    assert len(contact_case.list_cases()) == 1
    assert len(contact.sender.sent) == 1


def test_a_renewed_draft_keeps_its_nonce_across_retries(contact, clock):
    client = contact.web.test_client()
    token = _form_token(client)
    clock.value += 3601
    _expire_browser_session(client)

    first = _post_form(client, token, message="Mein langer Entwurf")
    fresh = re.search(r'name="form_token" value="([^"]+)"', first.text)[1]
    clock.value += 5
    _post_form(client, fresh, message="Mein langer Entwurf")
    _expire_browser_session(client)
    retry = _post_form(client, token, message="Mein langer Entwurf")
    again = re.search(r'name="form_token" value="([^"]+)"', retry.text)
    if again:
        clock.value += 5
        _post_form(client, again[1], message="Mein langer Entwurf")

    assert len(contact_case.list_cases()) == 1
    assert len(contact.sender.sent) == 1


def test_a_too_fast_submit_from_another_session_stays_silent(contact, clock):
    client = contact.web.test_client()
    token = _form_token(client)
    clock.value += 1
    _expire_browser_session(client)

    response = _post_form(client, token)

    assert "Vielen Dank für Ihre Meldung" in response.text
    assert contact_case.list_cases() == []


def test_a_restored_draft_keeps_its_fill_time(contact, clock):
    client = contact.web.test_client()
    token = _form_token(client)
    clock.value += contact_cases.MAX_FORM_AGE_SECONDS + 1
    restored = _post_form(client, token)
    fresh = re.search(r'name="form_token" value="([^"]+)"', restored.text)[1]

    clock.value += 1
    _post_form(client, fresh)

    assert len(contact_case.list_cases()) == 1
    assert len(contact.sender.sent) == 1


def test_a_corrected_submission_keeps_its_fill_time(contact, clock):
    client = contact.web.test_client()
    token = _form_token(client)
    clock.value += 5
    rejected = _post_form(client, token, email="kein-mail")
    assert rejected.status_code == 422
    fresh = re.search(r'name="form_token" value="([^"]+)"', rejected.text)[1]

    clock.value += 1
    _post_form(client, fresh)

    assert len(contact_case.list_cases()) == 1


# --- Retention purge -------------------------------------------------------------

NOW = datetime.datetime(2026, 6, 1, 12, 0, tzinfo=datetime.UTC)
PAST_HORIZON = datetime.datetime(2025, 5, 1, tzinfo=datetime.UTC)
INSIDE_HORIZON = datetime.datetime(2025, 7, 1, tzinfo=datetime.UTC)


def _case_with_status(db, status, *, at):
    case = contact_case.create_case(
        topic="vnb_process",
        submitter_name="Erika Muster",
        submitter_email=SUBMITTER,
        locale="de-CH",
        fields={"vnb_name": "Netz Beispiel AG"},
        message="Ein Prozesshinweis.",
        form_nonce=secrets.token_hex(8),
    )
    with db.get_connection() as conn, conn.cursor() as cur:
        cur.execute(
            """
            UPDATE contact_cases
            SET status = %s, created_at = %s, updated_at = %s,
                closed_at = CASE WHEN %s = 'closed' THEN %s::timestamptz END
            WHERE id = %s
            """,
            (status, at, at, status, at, case["id"]),
        )
    return case["id"]


def _message_count(db, case_id):
    with db.get_connection() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT count(*) AS n FROM contact_case_messages WHERE case_id = %s",
            (case_id,),
        )
        return cur.fetchone()["n"]


def test_purge_deletes_only_closed_cases_past_the_horizon(contact):
    expired = _case_with_status(contact.db, "closed", at=PAST_HORIZON)
    recent = _case_with_status(contact.db, "closed", at=INSIDE_HORIZON)
    still_open = _case_with_status(contact.db, "open", at=PAST_HORIZON)
    answered = _case_with_status(contact.db, "answered", at=PAST_HORIZON)
    assert _message_count(contact.db, expired) == 1

    assert contact_case.purge_closed_cases(now=NOW) == {
        "cases_deleted": 1,
        "cited_cases_kept": 0,
    }

    assert contact_case.get_case(expired) is None
    assert _message_count(contact.db, expired) == 0
    for kept in (recent, still_open, answered):
        assert contact_case.get_case(kept) is not None
        assert _message_count(contact.db, kept) == 1
    assert contact_case.purge_closed_cases(now=NOW)["cases_deleted"] == 0


def test_horizon_follows_the_named_constant(contact, monkeypatch):
    case_id = _case_with_status(contact.db, "closed", at=INSIDE_HORIZON)
    monkeypatch.setattr(contact_case, "CLOSED_CASE_RETENTION_MONTHS", 6)

    assert contact_case.purge_closed_cases(now=NOW)["cases_deleted"] == 1
    assert contact_case.get_case(case_id) is None


def _utc(*parts):
    return datetime.datetime(*parts, tzinfo=datetime.UTC)


def test_leap_day_closing_expires_on_february_28_in_utc(contact):
    # PostgreSQL maps 2024-02-29 + 12 months to 2025-02-28, so the case
    # leaves on that day at its closing time.
    case_id = _case_with_status(contact.db, "closed", at=_utc(2024, 2, 29, 12, 0))

    before = contact_case.purge_closed_cases(now=_utc(2025, 2, 28, 11, 59))
    assert before["cases_deleted"] == 0
    assert contact_case.purge_closed_cases(now=_utc(2025, 2, 28, 12, 0)) == {
        "cases_deleted": 1,
        "cited_cases_kept": 0,
    }
    assert contact_case.get_case(case_id) is None


def test_horizon_ignores_the_session_time_zone_across_dst(contact, monkeypatch):
    original_cursor = contact_case._cursor

    @contextlib.contextmanager
    def zurich_cursor():
        with original_cursor() as cur:
            cur.execute("SET LOCAL TIME ZONE 'Europe/Zurich'")
            yield cur

    monkeypatch.setattr(contact_case, "_cursor", zurich_cursor)
    # Zurich switches to summer time on 2026-03-29; the UTC anniversary decides.
    case_id = _case_with_status(contact.db, "closed", at=_utc(2025, 3, 29, 12, 30))

    for early in (_utc(2026, 3, 29, 11, 30), _utc(2026, 3, 29, 12, 29)):
        assert contact_case.purge_closed_cases(now=early)["cases_deleted"] == 0
    assert contact_case.get_case(case_id) is not None
    exact = contact_case.purge_closed_cases(now=_utc(2026, 3, 29, 12, 30))
    assert exact["cases_deleted"] == 1
    assert contact_case.get_case(case_id) is None


def test_purge_skips_a_case_cited_as_evidence(contact, monkeypatch):
    cited = _case_with_status(contact.db, "closed", at=PAST_HORIZON)
    uncited = _case_with_status(contact.db, "closed", at=PAST_HORIZON)
    asked = []

    def cited_case_ids(cur, case_ids):
        asked.append(sorted(case_ids))
        return {cited}

    monkeypatch.setattr(contact_case, "cited_case_ids", cited_case_ids)

    assert contact_case.purge_closed_cases(now=NOW) == {
        "cases_deleted": 1,
        "cited_cases_kept": 1,
    }
    assert asked == [sorted([cited, uncited])]
    assert contact_case.get_case(cited) is not None
    assert _message_count(contact.db, cited) == 1
    assert contact_case.get_case(uncited) is None


def test_purge_runs_behind_the_cron_secret_and_returns_counts_only(
    contact, monkeypatch, caplog
):
    _case_with_status(
        contact.db, "closed", at=datetime.datetime(2020, 1, 1, tzinfo=datetime.UTC)
    )
    monkeypatch.setitem(contact.web.config, "CRON_SECRET", "synthetic-cron-secret")
    client = contact.web.test_client()

    assert client.post("/api/cron/purge-contact-cases").status_code == 403
    with caplog.at_level("INFO"):
        response = client.post(
            "/api/cron/purge-contact-cases",
            headers={"X-Cron-Secret": "synthetic-cron-secret"},
        )

    assert response.status_code == 200
    assert response.get_json() == {"cases_deleted": 1, "cited_cases_kept": 0}
    assert SUBMITTER not in caplog.text
    assert "Erika Muster" not in caplog.text
    assert "Prozesshinweis" not in caplog.text


def test_purge_failure_answers_503_without_details(contact, monkeypatch):
    def unavailable(now=None):
        raise contact_case.ContactCaseStoreError("Contact case storage unavailable")

    monkeypatch.setattr(contact_case, "purge_closed_cases", unavailable)
    monkeypatch.setitem(contact.web.config, "CRON_SECRET", "synthetic-cron-secret")

    response = contact.web.test_client().post(
        "/api/cron/purge-contact-cases",
        headers={"X-Cron-Secret": "synthetic-cron-secret"},
    )

    assert response.status_code == 503
    assert response.get_json() == {"error": "contact_case_purge_failed"}


# --- Every public topic ------------------------------------------------------------

PUBLIC_TOPICS = {
    "vnb_process": SimpleNamespace(
        path=FORM,
        title="LEG-Prozess beschreiben oder korrigieren",
        fields=_fields(),
        structured={
            "vnb_name": "Netz Beispiel AG",
            "filing_channel": "portal",
            "source_url": "https://netz.example.ch/leg",
        },
    ),
    "filing_report": SimpleNamespace(
        path="/kontakt/anmeldung-melden",
        title="Erfahrung mit einer LEG-Anmeldung melden",
        fields={
            "name": "Erika Muster",
            "email": SUBMITTER,
            "vnb_name": "Netz Beispiel AG",
            "filing_channel": "email",
            "filed_on": "2026-11-02",
            "outcome": "more_requested",
            "message": "Der VNB wollte zusätzlich eine Unterschrift.",
        },
        structured={
            "vnb_name": "Netz Beispiel AG",
            "filing_channel": "email",
            "filed_on": "2026-11-02",
            "outcome": "more_requested",
        },
    ),
    "sdat_onboarding": SimpleNamespace(
        path="/kontakt/sdat-onboarding",
        title="Frage zu SDAT und Messdaten stellen",
        fields={
            "name": "Erika Muster",
            "email": SUBMITTER,
            "organisation_kind": "vnb",
            "organisation": "Netz Beispiel AG",
            "message": "Welches SDAT-Format braucht OpenLEG?",
        },
        structured={"organisation_kind": "vnb", "organisation": "Netz Beispiel AG"},
    ),
    "pilot_partner": SimpleNamespace(
        path="/kontakt/pilot-anmeldepaket",
        title="Das offene Anmeldepaket als Pilot testen",
        fields={
            "name": "Erika Muster",
            "email": SUBMITTER,
            "organisation_kind": "leg",
            "organisation": "LEG Sonnenhalde",
            "message": "Wir möchten unsere Anmeldung mit dem Paket einreichen.",
        },
        structured={"organisation_kind": "leg", "organisation": "LEG Sonnenhalde"},
    ),
}
EACH_TOPIC = pytest.mark.parametrize("topic_key", sorted(PUBLIC_TOPICS))


def _submit_topic(client, topic_key, environ_base=None, **overrides):
    spec = PUBLIC_TOPICS[topic_key]
    data = {
        "form_token": _form_token(client, spec.path),
        "website": "",
        **spec.fields,
        **overrides,
    }
    return client.post(spec.path, data=data, environ_base=environ_base or {})


def test_the_public_topic_set_is_pinned():
    assert set(contact_cases.TOPICS) == set(PUBLIC_TOPICS)
    for key, spec in PUBLIC_TOPICS.items():
        slug = spec.path.removeprefix("/kontakt/")
        assert contact_cases.topic_for_slug(slug).key == key


@EACH_TOPIC
def test_each_topic_form_is_localized_with_its_privacy_notice(contact, topic_key):
    spec = PUBLIC_TOPICS[topic_key]
    client = contact.web.test_client()
    german = client.get(spec.path)
    assert german.status_code == 200
    assert spec.title in german.text
    assert "AgentMail" in german.text
    assert "12 Monate" in german.text
    assert 'href="/datenschutz#kontaktformulare"' in german.text

    french = client.get(spec.path + "?lang=fr-CH")
    assert french.status_code == 200
    assert spec.title not in french.text
    assert "AgentMail" in french.text
    assert "12 mois" in french.text


@EACH_TOPIC
def test_each_topic_opens_a_filterable_case_with_only_its_fields(contact, topic_key):
    spec = PUBLIC_TOPICS[topic_key]
    response = _submit_topic(contact.web.test_client(), topic_key)

    assert response.status_code == 200
    assert "Vielen Dank für Ihre Meldung" in response.text
    case = _only_case()
    assert (case["topic"], case["status"]) == (topic_key, "open")
    assert case["fields"] == spec.structured
    assert contact_case.list_messages(case["id"])[0]["body"] == (spec.fields["message"])

    operator, _csrf = _operator(contact.web)
    own = operator.get(f"/admin/contact-cases?topic={topic_key}")
    assert case["reference"] in own.text
    other = next(key for key in PUBLIC_TOPICS if key != topic_key)
    assert (
        case["reference"]
        not in operator.get(f"/admin/contact-cases?topic={other}").text
    )


@EACH_TOPIC
def test_each_topic_confirmation_names_the_topic_without_submitted_text(
    contact, topic_key
):
    spec = PUBLIC_TOPICS[topic_key]
    written = {
        name: f"{value} ZX{index}81"
        for index, (name, value) in enumerate(spec.fields.items())
        if name in ("name", "vnb_name", "organisation", "message")
    }
    _submit_topic(contact.web.test_client(), topic_key, **written)

    (mail,) = contact.sender.sent
    combined = mail["subject"] + "\n" + mail["text"]
    for value in written.values():
        assert value not in combined
    for index in range(len(spec.fields)):
        assert f"ZX{index}81" not in combined
    assert spec.title in mail["text"]
    assert _only_case()["reference"] in mail["subject"]


@EACH_TOPIC
def test_each_topic_ignores_honeypot_and_too_fast_submits(
    contact, monkeypatch, topic_key
):
    client = contact.web.test_client()
    trapped = _submit_topic(client, topic_key, website="https://spam.example.com")
    monkeypatch.setattr(contact_cases, "MIN_FILL_SECONDS", 3600)
    fast = _submit_topic(client, topic_key)

    for response in (trapped, fast):
        assert response.status_code == 200
        assert "Vielen Dank für Ihre Meldung" in response.text
    assert contact_case.list_cases() == []
    assert contact.sender.sent == []


@EACH_TOPIC
def test_each_topic_is_rate_limited_per_client_address(limited, topic_key):
    path = PUBLIC_TOPICS[topic_key].path
    client = limited.web.test_client()
    statuses = [
        client.post(path, data={"website": "trap"}).status_code for _ in range(6)
    ]
    assert statuses == [200] * 5 + [429]


@EACH_TOPIC
def test_each_topic_confirmation_is_capped_per_recipient(limited, topic_key):
    for number in range(4):
        _submit_topic(
            limited.web.test_client(),
            topic_key,
            environ_base={"REMOTE_ADDR": f"10.0.2.{number}"},
            message=f"Meldung {number}",
        )

    states = sorted(
        (case["confirmation_state"], case["confirmation_error"])
        for case in contact_case.list_cases()
    )
    assert states == [("failed", "recipient_limit")] + [("sent", None)] * 3
    assert len(limited.sender.sent) == 3


@EACH_TOPIC
def test_each_topic_threads_replies_like_the_first(contact, topic_key):
    client = contact.web.test_client()
    _submit_topic(client, topic_key)
    case = _only_case()
    operator, csrf = _operator(contact.web)

    operator.post(
        f"/admin/contact-cases/{case['id']}/reply",
        data={"body": "Danke, eine Rückfrage.", "csrf_token": csrf},
    )
    assert contact.sender.replies == [
        {"message_id": "msg-1", "to": SUBMITTER, "text": "Danke, eine Rückfrage."}
    ]
    assert contact_case.get_case(case["id"])["status"] == "answered"

    _post_event(client, _inbound("thread-1"))
    assert contact_case.get_case(case["id"])["status"] == "open"
    assert [m["direction"] for m in contact_case.list_messages(case["id"])] == [
        "inbound",
        "outbound",
        "inbound",
    ]


@pytest.mark.parametrize("filed_on", ["2026-13-01", "02.11.2026", "2999-01-01"])
def test_filing_report_needs_a_past_iso_date(contact, filed_on):
    response = _submit_topic(
        contact.web.test_client(), "filing_report", filed_on=filed_on
    )
    assert response.status_code == 422
    assert contact_case.list_cases() == []


def test_filing_report_rejects_a_week_date(contact):
    response = _submit_topic(
        contact.web.test_client(), "filing_report", filed_on="2026-W01-1"
    )
    assert response.status_code == 422
    assert contact_case.list_cases() == []


def test_filing_report_shows_acceptance_as_accepted_in_english(contact, monkeypatch):
    monkeypatch.setitem(contact.web.config, "SITE_RELEASE_ENABLED", True)
    path = PUBLIC_TOPICS["filing_report"].path
    page = contact.web.test_client().get(path + "?lang=en")
    assert page.status_code == 200
    assert '<option value="accepted"' in page.text
    assert "Accepted" in page.text
    assert "Adopted" not in page.text


NEW_TOPIC_PATHS = (
    "/kontakt/anmeldung-melden",
    "/kontakt/sdat-onboarding",
    "/kontakt/pilot-anmeldepaket",
)


def test_contact_page_links_the_topic_forms_only_while_sending_works(
    contact, monkeypatch
):
    monkeypatch.setitem(contact.web.config, "SITE_RELEASE_ENABLED", True)
    client = contact.web.test_client()
    page = client.get("/kontakt")
    assert page.status_code == 200
    for path in NEW_TOPIC_PATHS:
        assert f'href="{path}"' in page.text
    assert "Erfahrung mit einer LEG-Anmeldung melden" in page.text

    french = client.get("/kontakt?lang=fr-CH")
    for path in NEW_TOPIC_PATHS:
        assert f'href="{path}?lang=fr-CH"' in french.text
    assert "Erfahrung mit einer LEG-Anmeldung melden" not in french.text

    contact.web.extensions[agentmail_sender.EXTENSION] = None
    off = client.get("/kontakt")
    assert off.status_code == 200
    for path in NEW_TOPIC_PATHS:
        assert path not in off.text


@pytest.mark.parametrize("path", [FORM, *NEW_TOPIC_PATHS, "/datenschutz"])
def test_retention_notice_matches_the_unimplemented_purge(contact, path):
    text = contact.web.test_client().get(path).text
    assert "bis die automatische Löschung" in text
    assert "VNB-Prozessverzeichnis" in text
    assert "Wir löschen den Fall 12 Monate" not in text
    assert "Wir löschen einen Kontaktfall 12 Monate" not in text


# --- Case queue, reply templates and closing ---------------------------------------


def _case_for(email):
    (case,) = [c for c in contact_case.list_cases() if c["submitter_email"] == email]
    return case


def _queue_references(page):
    return re.findall(r'href="/admin/contact-cases/\d+">(K-[0-9A-F]+)</a>', page.text)


def _count(page, topic, status):
    return int(re.search(rf'data-count="{topic}:{status}">(\d+)<', page.text)[1])


def test_queue_counts_filters_and_sorts_by_the_oldest_unanswered_message(contact):
    client = contact.web.test_client()
    operator, csrf = _operator(contact.web)
    emails = {name: f"{name}@example.ch" for name in ("a", "b", "c", "d", "e")}
    for name in ("a", "b", "c", "d"):
        _submit_topic(client, "vnb_process", email=emails[name])
    _submit_topic(client, "sdat_onboarding", email=emails["e"])
    cases = {name: _case_for(email) for name, email in emails.items()}

    for name in ("a", "b", "d"):
        operator.post(
            f"/admin/contact-cases/{cases[name]['id']}/reply",
            data={"body": "Rückfrage", "csrf_token": csrf},
        )
    # A and B wait again since their inbound replies; B has waited longest.
    for name, received in (
        ("a", "2026-12-01T08:00:00Z"),
        ("b", "2026-11-20T08:00:00Z"),
    ):
        payload = _inbound(cases[name]["thread_id"], message_id=f"in-{name}")
        payload["message"]["timestamp"] = received
        _post_event(client, payload)
    operator.post(
        f"/admin/contact-cases/{cases['e']['id']}/close",
        data={
            "csrf_token": csrf,
            "answers": _shown_through(operator, cases["e"]["id"]),
        },
    )

    listing = operator.get("/admin/contact-cases")
    # Waiting cases first, longest wait first; then the rest, newest first.
    assert _queue_references(listing) == [
        cases[name]["reference"] for name in ("b", "a", "c", "e", "d")
    ]
    assert _count(listing, "vnb_process", "open") == 3
    assert _count(listing, "vnb_process", "answered") == 1
    assert _count(listing, "vnb_process", "closed") == 0
    assert _count(listing, "sdat_onboarding", "closed") == 1
    assert _count(listing, "pilot_partner", "open") == 0

    open_vnb = operator.get("/admin/contact-cases?topic=vnb_process&status=open")
    assert _queue_references(open_vnb) == [
        cases[name]["reference"] for name in ("b", "a", "c")
    ]
    answered = operator.get("/admin/contact-cases?status=answered")
    assert _queue_references(answered) == [cases["d"]["reference"]]
    closed = operator.get("/admin/contact-cases?status=closed&topic=sdat_onboarding")
    assert _queue_references(closed) == [cases["e"]["reference"]]


def test_every_public_topic_has_german_and_french_reply_templates():
    from email_localization import gettext as recipient_gettext

    for topic in contact_cases.TOPICS.values():
        assert topic.reply_templates, topic.key
        keys = [template.key for template in topic.reply_templates]
        assert len(keys) == len(set(keys)), topic.key
        for template in topic.reply_templates:
            values = {"name": "N", "reference": "K-1"}
            german = recipient_gettext(template.body, locale="de_CH", **values)
            french = recipient_gettext(template.body, locale="fr_CH", **values)
            assert german == template.body % values
            assert "ß" not in german
            assert french != german, (topic.key, template.key)
            assert "K-1" in french and "N" in french


def _textarea(page):
    match = re.search(
        r'<textarea id="body"[^>]*>(.*?)</textarea>', page.text, re.DOTALL
    )
    return html.unescape(match[1])


@EACH_TOPIC
@pytest.mark.parametrize(
    ("lang", "greeting", "foreign"),
    [("", "Guten Tag", "Bonjour"), ("?lang=fr-CH", "Bonjour", "Guten Tag")],
)
def test_a_template_prefills_the_reply_in_the_case_locale(
    contact, topic_key, lang, greeting, foreign
):
    client = contact.web.test_client()
    spec = PUBLIC_TOPICS[topic_key]
    token = _form_token(client, spec.path + lang)
    client.post(
        spec.path + lang, data={"form_token": token, "website": "", **spec.fields}
    )
    case = _only_case()
    operator, csrf = _operator(contact.web)
    detail = f"/admin/contact-cases/{case['id']}"

    assert _textarea(operator.get(detail)) == ""
    assert _textarea(operator.get(detail + "?template=unknown")) == ""
    for template in contact_cases.TOPICS[topic_key].reply_templates:
        page = operator.get(f"{detail}?template={template.key}")
        assert page.status_code == 200
        text = _textarea(page)
        assert text.startswith(f"{greeting} Erika Muster")
        assert foreign not in text
        assert case["reference"] in text

    edited = re.sub(r"\[[^\]]+\]", "Bitte senden Sie uns die Unterlagen.", text)
    edited = edited.replace("Erika Muster", "Frau Muster") + "\nP.S. Bearbeitet."
    response = operator.post(
        f"{detail}/reply", data={"body": edited, "csrf_token": csrf}
    )
    assert response.status_code == 303
    assert contact.sender.replies[-1]["text"] == edited
    case = contact_case.get_case(case["id"])
    assert case["status"] == "answered"
    assert contact_case.list_messages(case["id"])[-1]["direction"] == "outbound"


def _template_with_placeholder(topic_key):
    for template in contact_cases.TOPICS[topic_key].reply_templates:
        if "[" in template.body:
            return template
    raise AssertionError(topic_key)


def test_inserting_a_template_keeps_the_typed_draft(contact):
    _submit(contact.web.test_client())
    case = _only_case()
    operator, csrf = _operator(contact.web)
    template = _template_with_placeholder(case["topic"])
    path = f"/admin/contact-cases/{case['id']}/template"
    form = {"body": "Schon notiert.", "template": template.key}

    assert operator.post(path, data=form).status_code == 403
    page = operator.post(path, data={**form, "csrf_token": csrf})

    assert page.status_code == 200
    text = _textarea(page)
    assert text.startswith("Schon notiert.\n\n")
    assert case["reference"] in text
    assert contact.sender.replies == []
    empty = operator.post(path, data={"template": template.key, "csrf_token": csrf})
    assert _textarea(empty).startswith("Guten Tag")


@pytest.mark.parametrize("lang", ["", "?lang=fr-CH"])
def test_a_reply_with_an_unedited_template_placeholder_is_refused(contact, lang):
    client = contact.web.test_client()
    spec = PUBLIC_TOPICS["sdat_onboarding"]
    token = _form_token(client, spec.path + lang)
    client.post(
        spec.path + lang, data={"form_token": token, "website": "", **spec.fields}
    )
    case = _only_case()
    operator, csrf = _operator(contact.web)
    template = _template_with_placeholder("sdat_onboarding")
    draft = contact_cases.render_reply_template(case, template.key)

    response = operator.post(
        f"/admin/contact-cases/{case['id']}/reply",
        data={"body": draft, "csrf_token": csrf},
    )

    assert response.status_code == 422
    assert _textarea(response) == draft.strip()
    assert contact.sender.replies == []
    assert contact_case.get_case(case["id"])["status"] == "open"


def test_brackets_in_the_submitter_name_are_not_a_placeholder(contact):
    _submit(contact.web.test_client(), name="Erika Muster [Netz AG]")
    case = _only_case()
    operator, csrf = _operator(contact.web)
    template = _template_with_placeholder(case["topic"])
    draft = contact_cases.render_reply_template(case, template.key)
    filled = re.sub(r"\[Ihre [A-Za-z]+\]", "Bitte senden Sie uns den Link.", draft)
    assert "[Netz AG]" in filled

    response = operator.post(
        f"/admin/contact-cases/{case['id']}/reply",
        data={"body": filled, "csrf_token": csrf},
    )

    assert response.status_code == 303
    assert contact.sender.replies[-1]["text"] == filled.strip()


def test_inserting_a_template_after_another_admin_closed_keeps_the_draft(contact):
    _submit(contact.web.test_client())
    case = _only_case()
    operator, csrf = _operator(contact.web)
    template = _template_with_placeholder(case["topic"])
    contact_case.close_case(case["id"])

    page = operator.post(
        f"/admin/contact-cases/{case['id']}/template",
        data={"body": "Mein Entwurf.", "template": template.key, "csrf_token": csrf},
    )

    assert page.status_code == 409
    match = re.search(
        r"<textarea[^>]*readonly[^>]*>(.*?)</textarea>", page.text, re.DOTALL
    )
    assert match and html.unescape(match[1]) == "Mein Entwurf."
    assert 'id="body"' not in page.text
    assert contact.sender.replies == []


def test_a_placeholder_inside_the_submitter_name_does_not_block_a_reply(contact):
    _submit(contact.web.test_client(), name="Erika Muster [Ihre Frage]")
    case = _only_case()
    operator, csrf = _operator(contact.web)
    template = _template_with_placeholder(case["topic"])
    draft = contact_cases.render_reply_template(case, template.key)
    head, marker, tail = draft.rpartition("[Ihre Frage]")
    filled = head + "Bitte senden Sie uns den Link." + tail
    assert marker and "Erika Muster [Ihre Frage]" in filled

    response = operator.post(
        f"/admin/contact-cases/{case['id']}/reply",
        data={"body": filled, "csrf_token": csrf},
    )

    assert response.status_code == 303


@pytest.mark.parametrize("name", ["Ihre", "Frage", "[", "[Ihre Frage]"])
def test_a_name_inside_a_placeholder_still_catches_the_placeholder(contact, name):
    _submit(contact.web.test_client(), name=name)
    case = _only_case()
    operator, csrf = _operator(contact.web)
    template = _template_with_placeholder(case["topic"])
    draft = contact_cases.render_reply_template(case, template.key)
    # Dropping the name from the greeting must not hide the body marker.
    without_name = draft.replace(f"Guten Tag {name}", "Guten Tag", 1)

    for body in (draft, without_name):
        response = operator.post(
            f"/admin/contact-cases/{case['id']}/reply",
            data={"body": body, "csrf_token": csrf},
        )
        assert response.status_code == 422
    assert contact.sender.replies == []


def test_a_marker_name_repeated_inside_a_body_line_is_still_caught(contact):
    name = "[Ihre Frage]"
    _submit(contact.web.test_client(), name=name)
    case = _only_case()
    operator, csrf = _operator(contact.web)
    template = _template_with_placeholder(case["topic"])
    draft = contact_cases.render_reply_template(case, template.key)
    head, _marker, tail = draft.rpartition(name)
    body = head + f"Antwort: Guten Tag {name}?" + tail

    response = operator.post(
        f"/admin/contact-cases/{case['id']}/reply",
        data={"body": body, "csrf_token": csrf},
    )

    assert response.status_code == 422
    assert contact.sender.replies == []


def test_a_closed_case_ignores_a_template_link(contact):
    _submit(contact.web.test_client())
    case = _only_case()
    operator, _csrf = _operator(contact.web)
    template = _template_with_placeholder(case["topic"])
    contact_case.close_case(case["id"])

    page = operator.get(f"/admin/contact-cases/{case['id']}?template={template.key}")

    assert page.status_code == 200
    assert "unsent-draft" not in page.text


def test_inserting_a_template_keeps_the_drafts_leading_indentation(contact):
    _submit(contact.web.test_client())
    case = _only_case()
    operator, csrf = _operator(contact.web)
    template = _template_with_placeholder(case["topic"])

    page = operator.post(
        f"/admin/contact-cases/{case['id']}/template",
        data={
            "body": "  - eingerückt\r\n",
            "template": template.key,
            "csrf_token": csrf,
        },
    )

    assert _textarea(page).startswith("  - eingerückt\n\nGuten Tag")


def test_closing_needs_an_admin_session_and_csrf(contact):
    _submit(contact.web.test_client())
    case = _only_case()
    path = f"/admin/contact-cases/{case['id']}/close"
    anonymous = contact.web.test_client()
    operator, csrf = _operator(contact.web)

    assert anonymous.post(path).status_code == 403
    assert (
        anonymous.post(path, headers={"X-Admin-Token": ADMIN_TOKEN}).status_code == 403
    )
    assert operator.post(path).status_code == 403
    assert operator.post(path, data={"csrf_token": "x"}).status_code == 403
    assert contact_case.get_case(case["id"])["status"] == "open"
    assert contact_case.list_events(case["id"]) == []

    shown = _shown_through(operator, case["id"])
    closing = operator.post(path, data={"csrf_token": csrf, "answers": shown})
    assert closing.status_code == 303
    case = contact_case.get_case(case["id"])
    assert case["status"] == "closed"
    assert case["closed_at"] is not None
    assert [e["action"] for e in contact_case.list_events(case["id"])] == ["closed"]

    # Closing again changes nothing; a closed case offers no reply or close form.
    assert operator.post(path, data={"csrf_token": csrf}).status_code == 303
    assert len(contact_case.list_events(case["id"])) == 1
    page = operator.get(f"/admin/contact-cases/{case['id']}")
    assert "Geschlossen" in page.text
    assert "/reply" not in page.text
    assert "/close" not in page.text
    reply = operator.post(
        f"/admin/contact-cases/{case['id']}/reply",
        data={"body": "Noch etwas", "csrf_token": csrf},
    )
    assert reply.status_code == 409
    assert contact.sender.replies == []


def test_an_answered_case_can_be_closed_and_inbound_mail_reopens_it(contact):
    client = contact.web.test_client()
    _submit(client)
    case = _only_case()
    operator, csrf = _operator(contact.web)
    operator.post(
        f"/admin/contact-cases/{case['id']}/reply",
        data={"body": "Erledigt.", "csrf_token": csrf},
    )
    assert contact_case.get_case(case["id"])["status"] == "answered"

    operator.post(
        f"/admin/contact-cases/{case['id']}/close",
        data={"csrf_token": csrf, "answers": _shown_through(operator, case["id"])},
    )
    assert contact_case.get_case(case["id"])["status"] == "closed"

    _post_event(client, _inbound(case["thread_id"], message_id="in-late"))

    case = contact_case.get_case(case["id"])
    assert case["status"] == "open"
    assert case["closed_at"] is None
    assert contact_case.list_messages(case["id"])[-1]["direction"] == "inbound"
    assert [e["action"] for e in contact_case.list_events(case["id"])] == [
        "closed",
        "reopened",
    ]
    assert "Wieder geöffnet" in operator.get(f"/admin/contact-cases/{case['id']}").text


def test_inbound_mail_on_an_answered_case_sets_it_open(contact):
    client = contact.web.test_client()
    _submit(client)
    case = _only_case()
    operator, csrf = _operator(contact.web)
    operator.post(
        f"/admin/contact-cases/{case['id']}/reply",
        data={"body": "Rückfrage", "csrf_token": csrf},
    )

    _post_event(client, _inbound(case["thread_id"], message_id="in-answer"))

    case = contact_case.get_case(case["id"])
    assert case["status"] == "open"
    assert case["awaiting_since"] == datetime.datetime(
        2026, 12, 10, 9, 30, tzinfo=datetime.UTC
    )
    assert contact_case.list_events(case["id"]) == []


def _shown_through(operator, case_id):
    page = operator.get(f"/admin/contact-cases/{case_id}")
    return re.search(r'name="answers" value="(\d+)"', page.text)[1]


def test_closing_from_a_page_that_missed_new_mail_keeps_the_case_open(contact):
    client = contact.web.test_client()
    _submit(client)
    case = _only_case()
    operator, csrf = _operator(contact.web)
    shown = _shown_through(operator, case["id"])
    _post_event(client, _inbound("thread-1", message_id="in-unseen"))

    response = operator.post(
        f"/admin/contact-cases/{case['id']}/close",
        data={"csrf_token": csrf, "answers": shown},
    )

    assert response.status_code == 409
    assert "Lesen Sie sie, bevor Sie den Fall schliessen" in response.text
    assert "Danke, hier die Details." in response.text
    case = contact_case.get_case(case["id"])
    assert case["status"] == "open"
    assert case["awaiting_since"] is not None
    assert contact_case.list_events(case["id"]) == []


def test_inbound_committed_while_a_close_waits_for_the_case_keeps_it_open(contact):
    import threading

    import database

    _submit(contact.web.test_client())
    case = _only_case()
    shown = contact_case.list_messages(case["id"])[-1]["id"]
    outcome = {}

    def close():
        try:
            outcome["closed"] = contact_case.close_case(case["id"], seen_through=shown)
        except contact_case.NewerInboundMessage:
            outcome["closed"] = "newer"

    worker = threading.Thread(target=close, daemon=True)
    with database.get_connection() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT id FROM contact_cases WHERE id = %s FOR UPDATE", (case["id"],)
        )
        cur.execute(
            """
            INSERT INTO contact_case_messages
                (case_id, direction, sender, body, provider_message_id, occurred_at)
            VALUES (%s, 'inbound', %s, 'Noch etwas', 'in-race',
                    '2026-12-10T09:30:00Z')
            """,
            (case["id"], SUBMITTER),
        )
        worker.start()
        _wait_for_lock_waiter()
    worker.join(10)

    assert outcome["closed"] == "newer"
    case = contact_case.get_case(case["id"])
    assert case["status"] == "open"
    assert case["awaiting_since"] is not None


def test_a_reply_accepted_while_the_case_closes_is_logged_and_stays_closed(contact):
    client = contact.web.test_client()
    _submit(client)
    case = _only_case()
    operator, csrf = _operator(contact.web)
    shown = _shown_through(operator, case["id"])
    closer, closer_csrf = _operator(contact.web)
    contact.sender.during_send = lambda: closer.post(
        f"/admin/contact-cases/{case['id']}/close",
        data={"csrf_token": closer_csrf, "answers": shown},
    )

    response = operator.post(
        f"/admin/contact-cases/{case['id']}/reply",
        data={"body": "Unterwegs", "csrf_token": csrf, "answers": shown},
    )

    assert response.status_code == 303
    assert len(contact.sender.replies) == 1
    outbound = contact_case.list_messages(case["id"])[-1]
    assert (outbound["direction"], outbound["body"]) == ("outbound", "Unterwegs")
    case = contact_case.get_case(case["id"])
    assert case["status"] == "closed"
    assert case["closed_at"] is not None
    assert [e["action"] for e in contact_case.list_events(case["id"])] == ["closed"]


def test_a_case_without_a_submitter_offers_only_closing(contact):
    case = contact_case.create_case(
        topic="vnb_process",
        submitter_name="",
        submitter_email="",
        locale="de",
        fields={},
        message="Website-Änderung",
        form_nonce=None,
    )
    path = f"/admin/contact-cases/{case['id']}"
    operator, csrf = _operator(contact.web)

    page = operator.get(path)
    assert page.status_code == 200
    assert f"{path}/reply" not in page.text
    assert f"{path}/resend-confirmation" not in page.text
    assert f"{path}/close" in page.text

    reply = operator.post(f"{path}/reply", data={"body": "Hallo", "csrf_token": csrf})
    resend = operator.post(f"{path}/resend-confirmation", data={"csrf_token": csrf})
    assert reply.status_code == 409
    assert resend.status_code == 409
    assert contact.sender.sent == []
    assert contact.sender.replies == []
    assert contact_case.get_case(case["id"])["confirmation_state"] == "pending"

    shown = _shown_through(operator, case["id"])
    closed = operator.post(f"{path}/close", data={"csrf_token": csrf, "answers": shown})
    assert closed.status_code == 303
    assert contact_case.get_case(case["id"])["status"] == "closed"


def test_inserting_a_template_on_an_open_case_without_a_submitter_is_no_conflict(
    contact,
):
    case = contact_case.create_case(
        topic="vnb_process",
        submitter_name="",
        submitter_email="",
        locale="de",
        fields={},
        message="Website-Änderung",
        form_nonce=None,
    )
    operator, csrf = _operator(contact.web)

    page = operator.post(
        f"/admin/contact-cases/{case['id']}/template",
        data={"body": "Notiz", "template": "question", "csrf_token": csrf},
    )

    assert page.status_code == 200
    assert "inzwischen geschlossen" not in page.text

    contact_case.close_case(case["id"])
    closed = operator.post(
        f"/admin/contact-cases/{case['id']}/template",
        data={"body": "Notiz", "template": "question", "csrf_token": csrf},
    )
    assert closed.status_code == 409
    assert "inzwischen geschlossen" in closed.text
