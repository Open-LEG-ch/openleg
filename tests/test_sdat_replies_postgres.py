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


def _record(original, kind=sdat_replies.MODEL_ERROR):
    return ledger.record_reply(
        territory="dietikon",
        kind=kind,
        reason="E14" if kind == sdat_replies.MODEL_ERROR else None,
        original=original,
        received_at=RECEIVED,
        due_at=sdat_replies.due_at(RECEIVED),
    )


def test_the_ledger_keeps_one_row_per_reply_and_reports_overdue(interest_database):
    assert interest_database.upsert_tenant("dietikon", {})
    header = sdat_replies.read_header(SAMPLE)

    assert _record(header) is True
    assert _record(header) is False
    assert _record(None, sdat_replies.SYNTAX_ERROR) is True

    (reply,) = ledger.unsent_replies()
    assert reply.original == header
    ledger.mark_failed(reply.id, "ConnectionResetError")
    (retry,) = ledger.unsent_replies()
    assert (retry.state, retry.attempts) == (sdat_replies.FAILED, 1)

    late = ledger.reply_summary(RECEIVED + timedelta(days=2))
    assert late["counts"] == {
        "pending": 0,
        "sent": 0,
        "failed": 1,
        "manual": 1,
        "overdue": 2,
    }
    assert {row["kind"] for row in late["overdue"]} == {"313", "syntax_error"}

    ledger.mark_sent(reply.id, "NAME.xml")
    assert ledger.unsent_replies() == []
    ledger.mark_failed(reply.id, "late")
    after = ledger.reply_summary(RECEIVED + timedelta(days=2))["counts"]
    assert (after["sent"], after["failed"], after["overdue"]) == (1, 0, 1)
