# SPDX-License-Identifier: AGPL-3.0-or-later
"""Admin operations on a contact case, through the module and without HTTP.

Each test calls ``contact_cases`` directly with real PostgreSQL and the
recording AgentMail fake. The admin routes only translate these outcomes.
"""

import secrets

import pytest

import contact_cases
from contact_cases import Outcome
from store import contact_case
from tests import test_contact_cases_postgres as contact_tests

app_module = contact_tests.app_module
interest_database = contact_tests.interest_database
contact = contact_tests.contact

SUBMITTER = contact_tests.SUBMITTER

pytestmark = pytest.mark.integration


@pytest.fixture
def module(contact):
    with contact.web.app_context():
        yield contact


def _case(*, email=SUBMITTER, confirmed=True):
    case = contact_case.create_case(
        topic="vnb_process",
        submitter_name="Erika Muster",
        submitter_email=email,
        locale="de-CH",
        fields={"vnb_name": "Netz Beispiel AG"},
        message="Die LEG meldet sich über unser Portal an.",
        form_nonce=secrets.token_hex(8),
    )
    if confirmed:
        assert contact_cases.send_confirmation(case) is True
    return contact_case.get_case(case["id"])


def _inbound(case, message_id="in-1"):
    contact_case.append_inbound(
        case["thread_id"],
        sender=SUBMITTER,
        body="Noch eine Frage.",
        provider_message_id=message_id,
        received_at="2026-12-10T09:30:00Z",
    )
    return contact_case.list_messages(case["id"])[-1]["id"]


def _fresh(case):
    return contact_case.get_case(case["id"])


# --- Which operations a status allows ------------------------------------------


def test_an_open_or_answered_case_allows_reply_and_close(module):
    case = _case()
    assert contact_cases.allowed_operations(case) == {
        contact_cases.REPLY,
        contact_cases.CLOSE,
    }
    contact_cases.reply(case, "Danke.")
    assert _fresh(case)["status"] == "answered"
    assert contact_cases.allowed_operations(_fresh(case)) == {
        contact_cases.REPLY,
        contact_cases.CLOSE,
    }


def test_a_closed_case_allows_no_reply_and_no_close(module):
    case = _case()
    contact_cases.close(case)
    assert contact_cases.allowed_operations(_fresh(case)) == frozenset()


def test_an_unconfirmed_case_allows_resending_the_confirmation_even_closed(module):
    case = _case(confirmed=False)
    assert contact_cases.RESEND_CONFIRMATION in contact_cases.allowed_operations(case)
    contact_cases.close(case)
    assert contact_cases.allowed_operations(_fresh(case)) == {
        contact_cases.RESEND_CONFIRMATION
    }


def test_a_case_without_a_submitter_allows_only_closing(module):
    case = _case(email="", confirmed=False)
    assert contact_cases.allowed_operations(case) == {contact_cases.CLOSE}


# --- Reply ---------------------------------------------------------------------


def test_a_reply_is_sent_in_the_case_thread_and_logged(module):
    case = _case()

    result = contact_cases.reply(case, "  Danke für die Angaben.\r\n")

    assert result.outcome is Outcome.DONE
    assert module.sender.replies == [
        {"message_id": "msg-1", "to": SUBMITTER, "text": "Danke für die Angaben."}
    ]
    assert contact_case.list_messages(case["id"])[-1]["body"] == (
        "Danke für die Angaben."
    )


@pytest.mark.parametrize(
    "text", ["", " \r\n ", "x" * (contact_cases.REPLY_MAX_CHARS + 1)]
)
def test_an_empty_or_too_long_reply_is_refused(module, text):
    case = _case()

    result = contact_cases.reply(case, text)

    assert result.outcome is Outcome.REPLY_TEXT_INVALID
    assert result.text == text.replace("\r\n", "\n").strip()
    assert module.sender.replies == []


def test_the_reply_limit_is_the_message_log_limit(module):
    case = _case()
    longest = "x" * contact_cases.REPLY_MAX_CHARS

    assert contact_cases.reply(case, longest).outcome is Outcome.DONE
    assert contact_case.list_messages(case["id"])[-1]["body"] == longest


def test_a_reply_with_an_unfilled_placeholder_is_refused(module):
    case = _case()
    draft = contact_cases.render_reply_template(case, "question")

    result = contact_cases.reply(case, draft)

    assert result.outcome is Outcome.UNFILLED_PLACEHOLDER
    assert result.placeholder == "[Ihre Frage]"
    assert result.text == draft
    assert module.sender.replies == []


def test_a_reply_on_a_closed_case_is_refused(module):
    case = _case()
    contact_cases.close(case)

    result = contact_cases.reply(_fresh(case), "Noch etwas")

    assert result.outcome is Outcome.CASE_CLOSED
    assert result.text == "Noch etwas"
    assert module.sender.replies == []


def test_a_reply_without_a_thread_is_refused(module):
    case = _case(confirmed=False)

    assert contact_cases.reply(case, "Danke").outcome is Outcome.NO_THREAD
    assert module.sender.replies == []


def test_a_reply_without_a_submitter_is_refused(module):
    case = _case(email="", confirmed=False)

    assert contact_cases.reply(case, "Danke").outcome is Outcome.NO_SUBMITTER


def test_a_reply_the_provider_refuses_reports_send_failed(module):
    case = _case()
    module.sender.fail = True

    result = contact_cases.reply(case, "Danke")

    assert result.outcome is Outcome.SEND_FAILED
    assert result.text == "Danke"
    assert len(contact_case.list_messages(case["id"])) == 1


# --- Close ---------------------------------------------------------------------


def test_closing_logs_the_closing_once(module):
    case = _case()

    assert contact_cases.close(case).outcome is Outcome.DONE
    assert contact_cases.close(_fresh(case)).outcome is Outcome.UNCHANGED
    assert [e["action"] for e in contact_case.list_events(case["id"])] == ["closed"]


def test_closing_from_a_page_that_missed_new_mail_is_refused(module):
    case = _case()
    seen = contact_case.list_messages(case["id"])[-1]["id"]
    _inbound(case)

    result = contact_cases.close(case, last_seen=seen)

    assert result.outcome is Outcome.NEWER_INBOUND
    assert _fresh(case)["status"] == "open"


def test_closing_a_case_mail_reopened_after_loading_checks_the_new_mail(module):
    case = _case()
    seen = contact_case.list_messages(case["id"])[-1]["id"]
    contact_cases.close(case)
    loaded = _fresh(case)
    _inbound(case)

    result = contact_cases.close(loaded, last_seen=seen)

    assert result.outcome is Outcome.NEWER_INBOUND
    assert _fresh(case)["status"] == "open"


def test_a_case_without_a_submitter_can_be_closed(module):
    case = _case(email="", confirmed=False)

    assert contact_cases.close(case).outcome is Outcome.DONE


# --- Without a last seen message, reply and close follow one rule -------------


def test_without_a_last_seen_message_a_reply_answers_everything_logged(module):
    case = _case()
    _inbound(case, "in-7")

    assert contact_cases.reply(case, "Danke").outcome is Outcome.DONE

    assert module.sender.replies[-1]["message_id"] == "in-7"
    assert _fresh(case)["status"] == "answered"


def test_without_a_last_seen_message_closing_covers_everything_logged(module):
    case = _case()
    _inbound(case)

    assert contact_cases.close(case).outcome is Outcome.DONE
    assert _fresh(case)["status"] == "closed"


# --- Resend confirmation -------------------------------------------------------


def test_resending_a_failed_confirmation_starts_the_thread(module):
    module.sender.fail = True
    case = contact_case.create_case(
        topic="vnb_process",
        submitter_name="Erika Muster",
        submitter_email=SUBMITTER,
        locale="de-CH",
        fields={},
        message="Hallo",
        form_nonce=secrets.token_hex(8),
    )
    assert contact_cases.send_confirmation(case) is False
    module.sender.fail = False

    assert contact_cases.resend_confirmation(_fresh(case)).outcome is Outcome.DONE
    assert _fresh(case)["confirmation_state"] == "sent"
    assert len(module.sender.sent) == 1


def test_resending_a_sent_confirmation_sends_nothing(module):
    case = _case()

    assert contact_cases.resend_confirmation(case).outcome is Outcome.UNCHANGED
    assert len(module.sender.sent) == 1


def test_resending_while_another_attempt_sends_changes_nothing(module):
    case = _case(confirmed=False)
    assert contact_case.claim_confirmation(case["id"])

    assert contact_cases.resend_confirmation(case).outcome is Outcome.UNCHANGED
    assert module.sender.sent == []


def test_a_failed_resend_reports_send_failed(module):
    case = _case(confirmed=False)
    module.sender.fail = True

    assert contact_cases.resend_confirmation(case).outcome is Outcome.SEND_FAILED


def test_resending_without_a_submitter_is_refused(module):
    case = _case(email="", confirmed=False)

    assert contact_cases.resend_confirmation(case).outcome is Outcome.NO_SUBMITTER
    assert _fresh(case)["confirmation_state"] == "pending"


# --- Topics that take no mail --------------------------------------------------


def _internal_case(topic=contact_cases.WEBSITE_CHANGE, fields=None):
    # An address on the case must not make an internal topic take mail.
    return contact_case.create_case(
        topic=topic,
        submitter_name="",
        submitter_email=SUBMITTER,
        locale="de-CH",
        fields=fields or {},
        message="Die Seite zur LEG-Anmeldung hat sich geändert.",
        form_nonce=secrets.token_hex(8),
    )


def _with_thread(case):
    """Give the case a thread, so only its topic can stop a reply."""
    assert contact_case.claim_confirmation(case["id"])
    contact_case.record_confirmation_sent(
        case["id"], thread_id=f"thread-{case['id']}", message_id=f"m-{case['id']}"
    )
    return _fresh(case)


def _reply_attempts(db, case):
    with db.get_connection() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT count(*) AS n FROM contact_case_reply_attempts WHERE case_id = %s",
            (case["id"],),
        )
        return cur.fetchone()["n"]


def test_every_topic_declares_its_mail():
    for topic in contact_cases.TOPICS.values():
        assert topic.mail == contact_cases.SUBMITTER_MAIL, topic.key
    for topic in contact_cases.INTERNAL_TOPICS.values():
        assert topic.mail == contact_cases.NO_MAIL, topic.key
    assert contact_cases.NO_MAIL == contact_cases.Mail(
        submitter=False, confirmation=False, replies=False
    )


def test_confirming_a_case_whose_topic_takes_no_mail_claims_nothing(module):
    case = _internal_case()

    assert contact_cases.send_confirmation(case) is None
    assert contact_cases.resend_confirmation(case).outcome is Outcome.NO_MAIL
    fresh = _fresh(case)
    assert (fresh["confirmation_state"], fresh["confirmation_error"]) == (
        "pending",
        None,
    )
    assert module.sender.sent == []


def test_replying_on_a_case_whose_topic_takes_no_mail_sends_nothing(module):
    case = _with_thread(_internal_case())

    result = contact_cases.reply(case, "Danke für den Hinweis.")

    assert result.outcome is Outcome.NO_MAIL
    assert module.sender.replies == []
    assert _reply_attempts(module.db, case) == 0
    assert _fresh(case)["status"] == "open"
    assert contact_cases.allowed_operations(case) == {contact_cases.CLOSE}


@pytest.mark.parametrize("body", ["Danke.", "", "x" * 20000])
def test_a_closed_case_whose_topic_takes_no_mail_refuses_replies_as_no_mail(
    module, body
):
    case = _with_thread(_internal_case())
    contact_cases.close(case)
    operator, csrf = contact_tests._operator(module.web)

    result = contact_cases.reply(_fresh(case), body)
    replied = operator.post(
        f"/admin/contact-cases/{case['id']}/reply",
        data={"body": body, "csrf_token": csrf},
    )

    assert result.outcome is Outcome.NO_MAIL
    assert replied.status_code == 409
    assert "Bestätigung erneut" not in replied.text
    assert module.sender.replies == []


def test_a_template_insert_on_a_closed_internal_case_keeps_the_draft(module):
    case = _internal_case()
    contact_cases.close(case)
    operator, csrf = contact_tests._operator(module.web)

    response = operator.post(
        f"/admin/contact-cases/{case['id']}/template",
        data={"body": "Mein Entwurf", "template": "x", "csrf_token": csrf},
    )

    assert response.status_code == 409
    assert "inzwischen geschlossen" in response.text
    assert "Mein Entwurf" in response.text


def test_the_admin_registry_holds_every_public_and_internal_topic():
    # The throwaway topic below joins both; this pins how the admin one is built.
    assert contact_cases.ADMIN_TOPICS == {
        **contact_cases.TOPICS,
        **contact_cases.INTERNAL_TOPICS,
    }


@pytest.fixture
def throwaway_topic(monkeypatch):
    topic = contact_cases.Topic(
        key="throwaway_internal",
        slug="",
        title="Wegwerfthema",
        intro="",
        next_step="",
        fields=(),
        mail=contact_cases.NO_MAIL,
        field_links=(contact_cases.FieldLink("source", contact_cases.LINK_URL),),
    )
    monkeypatch.setitem(contact_cases.INTERNAL_TOPICS, topic.key, topic)
    monkeypatch.setitem(contact_cases.ADMIN_TOPICS, topic.key, topic)
    return topic


def test_a_second_internal_topic_needs_only_a_registry_entry(module, throwaway_topic):
    source = "https://quelle.example.ch/seite"
    case = _with_thread(_internal_case(throwaway_topic.key, {"source": source}))
    operator, csrf = contact_tests._operator(module.web)
    path = f"/admin/contact-cases/{case['id']}"

    page = operator.get(path).text
    listing = operator.get(f"/admin/contact-cases?topic={throwaway_topic.key}").text
    replied = operator.post(f"{path}/reply", data={"body": "Hallo", "csrf_token": csrf})
    resent = operator.post(f"{path}/resend-confirmation", data={"csrf_token": csrf})

    assert "Wegwerfthema" in page
    assert f'action="{path}/close"' in page
    assert f'action="{path}/reply"' not in page
    assert "resend-confirmation" not in page
    assert "Bestätigung" not in page
    assert f'<option value="{throwaway_topic.key}" selected>' in listing
    assert "Wegwerfthema" in listing
    assert page.count(f'href="{source}"') == listing.count(f'href="{source}"') == 1
    assert "<td>sent</td>" not in listing
    assert (replied.status_code, resent.status_code) == (409, 409)
    assert module.sender.sent == [] and module.sender.replies == []


def test_a_topic_that_takes_mail_still_shows_confirmation_and_reply(module):
    case = _case()
    operator, _csrf = contact_tests._operator(module.web)
    path = f"/admin/contact-cases/{case['id']}"

    page = operator.get(path).text
    listing = operator.get("/admin/contact-cases").text

    assert "Bestätigung" in page
    assert f'action="{path}/reply"' in page
    assert "<td>sent</td>" in listing


# --- Opening a case --------------------------------------------------------------


def _new_case(key, *, message="Erste Meldung"):
    return contact_cases.NewCase(
        topic=contact_cases.WEBSITE_CHANGE,
        submitter_name="Website-Monitor",
        submitter_email="",
        locale="de_CH",
        fields={"page_url": "https://netz.example.ch/leg"},
        message=message,
        idempotency_key=key,
    )


def test_the_same_idempotency_key_opens_one_case(module):
    first, created = contact_cases.open_case(_new_case("key-1"))
    again, created_again = contact_cases.open_case(_new_case("key-1", message="Neu"))

    assert created is True
    assert created_again is False
    assert again["id"] == first["id"]
    assert [m["body"] for m in contact_case.list_messages(first["id"])] == [
        "Erste Meldung"
    ]


def test_a_case_purged_between_insert_and_lookup_is_opened_again(module, monkeypatch):
    earlier, _created = contact_cases.open_case(_new_case("key-2"))
    lookup = contact_case.case_by_nonce

    def purged_first(key):
        # The retention purge deletes the earlier case after the insert hit it.
        with module.db.get_connection() as conn, conn.cursor() as cur:
            cur.execute("DELETE FROM contact_cases WHERE id = %s", (earlier["id"],))
        monkeypatch.setattr(contact_case, "case_by_nonce", lookup)
        return lookup(key)

    monkeypatch.setattr(contact_case, "case_by_nonce", purged_first)

    case, created = contact_cases.open_case(_new_case("key-2"))

    assert created is True
    assert case["id"] != earlier["id"]
    assert [c["id"] for c in contact_case.list_cases()] == [case["id"]]


def test_a_public_form_submission_opens_its_case_through_the_same_operation(module):
    topic = contact_cases.topic_for_slug("vnb-prozess")
    values = {
        "name": "Erika Muster",
        "email": SUBMITTER,
        "message": "Die LEG meldet sich über unser Portal an.",
        "vnb_name": "Netz Beispiel AG",
    }
    new = contact_cases.form_case(topic, values, locale="de-CH", form_nonce="nonce-1")

    case, created = contact_cases.open_case(new)
    replay, replayed = contact_cases.open_case(new)

    assert created is True
    assert replayed is False
    assert replay["id"] == case["id"]
    assert case["topic"] == topic.key
    assert case["submitter_email"] == SUBMITTER
    assert case["fields"] == {"vnb_name": "Netz Beispiel AG"}
