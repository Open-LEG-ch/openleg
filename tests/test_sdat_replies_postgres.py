# SPDX-License-Identifier: AGPL-3.0-or-later
"""The SDAT reply ledger on PostgreSQL: one row per reply, overdue surfaced."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

import sdat_replies
from store import sdat_replies as ledger
from tests import test_interest_postgres

interest_database = test_interest_postgres.interest_database
pytestmark = pytest.mark.integration

SAMPLE = (Path(__file__).parent / "fixtures/sdat_e66_sample.xml").read_bytes()
RECEIVED = datetime(2026, 1, 6, 9, 15, tzinfo=UTC)
RECEIVER = "00X-TEST-RECV--P"


def _record(original, kind=sdat_replies.MODEL_ERROR, fingerprint=None):
    return ledger.record_reply(
        territory="dietikon",
        kind=kind,
        reason="E14" if kind == sdat_replies.MODEL_ERROR else None,
        original=original,
        received_at=RECEIVED,
        due_at=sdat_replies.due_at(RECEIVED),
        fingerprint=fingerprint,
    )


def test_the_ledger_keeps_one_row_per_reply_and_reports_overdue(interest_database):
    assert interest_database.upsert_tenant("dietikon", {})
    header = sdat_replies.read_header(SAMPLE)

    assert _record(header) is True
    assert _record(header) is False
    assert _record(None, sdat_replies.SYNTAX_ERROR, "a" * 64) is True
    assert _record(None, sdat_replies.SYNTAX_ERROR, "a" * 64) is False
    with pytest.raises(ValueError):
        _record(None, sdat_replies.SYNTAX_ERROR)

    (reply,) = ledger.unsent_replies()
    assert reply.original == header
    assert ledger.mark_failed(reply.id, "ConnectionResetError", sdat_replies.PENDING)
    (retry,) = ledger.unsent_replies()
    assert (retry.state, retry.attempts) == (sdat_replies.FAILED, 1)

    late = ledger.reply_summary(RECEIVED + timedelta(days=2))
    assert late["counts"] == {
        "pending": 0,
        "publishing": 0,
        "sent": 0,
        "failed": 1,
        "manual": 1,
        "overdue": 2,
    }
    assert {row["kind"] for row in late["overdue"]} == {"313", "syntax_error"}

    assert ledger.mark_sent(reply.id, "NAME.xml", sdat_replies.FAILED)
    assert ledger.unsent_replies() == []
    assert not ledger.mark_failed(reply.id, "late", sdat_replies.FAILED)
    after = ledger.reply_summary(RECEIVED + timedelta(days=2))["counts"]
    assert (after["sent"], after["failed"], after["overdue"]) == (1, 0, 1)


def test_an_unconfirmed_publish_moves_to_manual(interest_database):
    assert interest_database.upsert_tenant("dietikon", {})
    _record(sdat_replies.read_header(SAMPLE))
    (reply,) = ledger.unsent_replies()

    assert ledger.mark_publishing(reply.id, sdat_replies.PENDING)
    (publishing,) = ledger.unsent_replies()
    assert (publishing.state, publishing.attempts) == (sdat_replies.PUBLISHING, 1)
    assert not ledger.mark_failed(reply.id, "late", sdat_replies.PENDING)
    assert ledger.unsent_replies()[0].state == sdat_replies.PUBLISHING

    assert ledger.mark_manual(reply.id, sdat_replies.PUBLISH_UNCONFIRMED)
    assert ledger.unsent_replies() == []
    summary = ledger.reply_summary(RECEIVED + timedelta(days=2))
    assert summary["counts"]["manual"] == 1
    assert summary["overdue"][0]["last_error"] == "publish_unconfirmed"


def test_a_confirmed_publish_counts_one_attempt(interest_database):
    assert interest_database.upsert_tenant("dietikon", {})
    _record(sdat_replies.read_header(SAMPLE))
    (reply,) = ledger.unsent_replies()

    assert ledger.mark_publishing(reply.id, sdat_replies.PENDING)
    assert ledger.mark_sent(reply.id, "NAME.xml", sdat_replies.PUBLISHING)

    assert ledger.unsent_replies() == []
    counts = ledger.reply_summary(RECEIVED)["counts"]
    assert (counts["sent"], counts["publishing"]) == (1, 0)


def test_a_transition_from_a_stale_state_changes_nothing(interest_database):
    assert interest_database.upsert_tenant("dietikon", {})
    _record(sdat_replies.read_header(SAMPLE))
    (reply,) = ledger.unsent_replies()

    assert ledger.mark_publishing(reply.id, sdat_replies.PENDING)
    # A second pass that still holds the pending row loses every transition.
    assert not ledger.mark_publishing(reply.id, sdat_replies.PENDING)
    assert not ledger.mark_sent(reply.id, "NAME.xml", sdat_replies.PENDING)
    assert not ledger.mark_failed(reply.id, "late", sdat_replies.PENDING)
    (publishing,) = ledger.unsent_replies()
    assert (publishing.state, publishing.attempts) == (sdat_replies.PUBLISHING, 1)


def test_a_second_concurrent_send_pass_is_skipped(interest_database):
    assert interest_database.upsert_tenant("dietikon", {})
    _record(sdat_replies.read_header(SAMPLE))
    env = {"OPENLEG_SDAT_REPLY_EXCHANGES": f"{RECEIVER}:E66"}

    def refuse():
        raise AssertionError("a busy pass must not connect")

    with ledger.exclusive_pass() as first:
        assert first is True
        with ledger.exclusive_pass() as second:
            assert second is False
        result = sdat_replies.send_configured(
            renderer=lambda reply: b"<x/>", connect=refuse, env=env
        )
    assert result == {"status": "busy"}
    assert ledger.unsent_replies()[0].state == sdat_replies.PENDING
    with ledger.exclusive_pass() as again:
        assert again is True
