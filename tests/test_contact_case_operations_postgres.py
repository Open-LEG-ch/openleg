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
