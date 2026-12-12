# SPDX-License-Identifier: AGPL-3.0-or-later
"""The SDAT reply ledger on PostgreSQL: one row per reply, overdue surfaced."""

import contextlib
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import psycopg2.extras
import psycopg2.pool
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
        "needs_attention": 0,
    }
    assert {row["kind"] for row in late["overdue"]} == {"313", "syntax_error"}

    assert ledger.mark_sent(reply.id, "NAME.xml", sdat_replies.FAILED)
    assert ledger.unsent_replies() == []
    assert not ledger.mark_failed(reply.id, "late", sdat_replies.FAILED)
    after = ledger.reply_summary(RECEIVED + timedelta(days=2))["counts"]
    assert (after["sent"], after["failed"], after["overdue"]) == (1, 0, 1)


def test_an_unconfirmed_publish_stays_publishing_and_needs_attention(
    interest_database,
):
    assert interest_database.upsert_tenant("dietikon", {})
    _record(sdat_replies.read_header(SAMPLE))
    (reply,) = ledger.unsent_replies()

    assert ledger.mark_publishing(reply.id, sdat_replies.PENDING)
    (publishing,) = ledger.unsent_replies()
    assert (publishing.state, publishing.attempts) == (sdat_replies.PUBLISHING, 1)
    assert not ledger.mark_failed(reply.id, "late", sdat_replies.PENDING)
    assert ledger.unsent_replies()[0].state == sdat_replies.PUBLISHING

    # Not yet due, but an unconfirmed publish needs an operator at once.
    assert ledger.mark_unconfirmed(reply.id, sdat_replies.PUBLISH_UNCONFIRMED)
    summary = ledger.reply_summary(RECEIVED)
    assert ledger.unsent_replies()[0].state == sdat_replies.PUBLISHING
    assert summary["counts"]["publishing"] == 1
    assert summary["counts"]["needs_attention"] == 1
    (row,) = summary["needs_attention"]
    assert (row["id"], row["last_error"]) == (reply.id, "publish_unconfirmed")

    assert ledger.mark_sent(reply.id, "NAME.xml", sdat_replies.PUBLISHING)
    assert not ledger.mark_unconfirmed(reply.id, "late")
    after = ledger.reply_summary(RECEIVED)
    assert after["counts"]["needs_attention"] == 0
    assert after["needs_attention"] == []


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
        assert first is not None
        with ledger.exclusive_pass() as second:
            assert second is None
        result = sdat_replies.send_configured(
            renderer=lambda reply: b"<x/>", connect=refuse, env=env
        )
    assert result == {"status": "busy"}
    assert ledger.unsent_replies()[0].state == sdat_replies.PENDING
    with ledger.exclusive_pass() as again:
        assert again is not None


class _FailingCommit:
    """A pooled connection whose first commit fails after the lock is taken."""

    def __init__(self, conn):
        self._conn = conn
        self.failed = False

    def commit(self):
        if not self.failed:
            self.failed = True
            raise psycopg2.OperationalError("commit lost")
        self._conn.commit()

    def __getattr__(self, name):
        return getattr(self._conn, name)


def test_a_failure_right_after_taking_the_lock_does_not_pool_it(
    interest_database, monkeypatch
):
    pool = interest_database._connection_pool
    raw = []

    @contextlib.contextmanager
    def failing_connection():
        with interest_database.get_connection() as conn:
            raw.append(conn)
            yield _FailingCommit(conn)

    original = ledger._get_connection
    monkeypatch.setattr(ledger, "_get_connection", failing_connection)
    with pytest.raises(psycopg2.OperationalError), ledger.exclusive_pass():
        pass
    monkeypatch.setattr(ledger, "_get_connection", original)

    # The connection that may hold the lock was closed, not pooled.
    assert raw[0].closed
    assert all(conn is not raw[0] for conn in pool._pool)
    with ledger.exclusive_pass() as again:
        assert again is not None


class _Client:
    def __init__(self):
        self.files = {}

    def mlsd(self, path, facts=()):
        prefix = path.rstrip("/") + "/"
        for name in list(self.files):
            if name.startswith(prefix):
                yield name[len(prefix) :], {"type": "file"}

    def storbinary(self, command, handle):
        self.files[command.removeprefix("STOR ")] = handle.read()

    def rename(self, source, target):
        self.files[target] = self.files.pop(source)

    def quit(self):
        pass


def test_a_send_pass_runs_on_a_pool_of_one_connection(interest_database, monkeypatch):
    assert interest_database.upsert_tenant("dietikon", {})
    _record(sdat_replies.read_header(SAMPLE))
    dsn = (
        interest_database._connection_pool._kwargs.get("dsn")
        or interest_database._connection_pool._args[0]
    )
    single = psycopg2.pool.ThreadedConnectionPool(
        1, 1, dsn, cursor_factory=psycopg2.extras.RealDictCursor
    )
    monkeypatch.setattr(interest_database, "_connection_pool", single)
    client = _Client()
    try:
        result = sdat_replies.send_configured(
            renderer=lambda reply: b"<x/>",
            connect=lambda: client,
            env={"OPENLEG_SDAT_REPLY_EXCHANGES": f"{RECEIVER}:E66"},
        )
        assert result["status"] == "ran" and result["sent"] == 1
        assert ledger.unsent_replies() == []
    finally:
        single.closeall()
    assert [name for name in client.files if name.endswith(".xml")]


def test_unconfirmed_publishing_rows_do_not_starve_pending_replies(interest_database):
    assert interest_database.upsert_tenant("dietikon", {})
    header = sdat_replies.read_header(SAMPLE)
    earlier = RECEIVED - timedelta(days=30)
    for index in range(200):
        assert ledger.record_reply(
            territory="dietikon",
            kind=sdat_replies.MODEL_ERROR,
            reason="E14",
            original=replace(header, document_id=f"STUCK-{index}"),
            received_at=earlier,
            due_at=sdat_replies.due_at(earlier),
        )
    for reply in ledger.unsent_replies():
        assert ledger.mark_publishing(reply.id, sdat_replies.PENDING)
    assert _record(header) is True

    client = _Client()
    result = sdat_replies.send_configured(
        renderer=lambda reply: b"<x/>",
        connect=lambda: client,
        env={"OPENLEG_SDAT_REPLY_EXCHANGES": f"{RECEIVER}:E66"},
    )

    assert result["sent"] == 1
    assert [r.state for r in ledger.unsent_replies(limit=500)].count(
        sdat_replies.PENDING
    ) == 0


def _failing_and_new(count):
    header = sdat_replies.read_header(SAMPLE)
    earlier = RECEIVED - timedelta(days=30)
    for index in range(count):
        assert ledger.record_reply(
            territory="dietikon",
            kind=sdat_replies.MODEL_ERROR,
            reason="E14",
            original=replace(header, document_id=f"FAILING-{index}"),
            received_at=earlier + timedelta(minutes=index),
            due_at=sdat_replies.due_at(earlier + timedelta(minutes=index)),
        )
    for reply in ledger.unsent_replies():
        assert ledger.mark_failed(reply.id, "rejected", sdat_replies.PENDING)
    for index in range(count):
        assert _record(replace(header, document_id=f"NEW-{index}")) is True


def test_pending_and_failed_replies_both_get_send_slots(interest_database):
    assert interest_database.upsert_tenant("dietikon", {})
    _failing_and_new(3)

    for limit in (4, 8):
        states = [r.state for r in ledger.unsent_replies(limit=limit)]
        assert len(states) == min(limit, 6)
        assert sdat_replies.PENDING in states
        assert sdat_replies.FAILED in states


def test_failed_replies_take_turns_for_the_retry_slots(interest_database):
    assert interest_database.upsert_tenant("dietikon", {})
    _failing_and_new(3)
    retried = []

    for _ in range(3):
        failed = [
            r for r in ledger.unsent_replies(limit=4) if r.state == sdat_replies.FAILED
        ]
        assert len(failed) == 1
        retried.append(failed[0].original.document_id)
        assert ledger.mark_failed(failed[0].id, "rejected", sdat_replies.FAILED)

    assert sorted(retried) == ["FAILING-0", "FAILING-1", "FAILING-2"]


def test_a_small_batch_follows_the_deadline(interest_database):
    assert interest_database.upsert_tenant("dietikon", {})
    header = sdat_replies.read_header(SAMPLE)
    assert _record(replace(header, document_id="OLDER")) is True
    later = RECEIVED + timedelta(days=1)
    assert ledger.record_reply(
        territory="dietikon",
        kind=sdat_replies.MODEL_ERROR,
        reason="E14",
        original=replace(header, document_id="NEWER"),
        received_at=later,
        due_at=sdat_replies.due_at(later),
    )
    newer = next(
        r for r in ledger.unsent_replies() if r.original.document_id == "NEWER"
    )
    assert ledger.mark_failed(newer.id, "rejected", sdat_replies.PENDING)

    (only,) = ledger.unsent_replies(limit=1)

    assert only.original.document_id == "OLDER"


def test_a_small_batch_takes_an_earlier_failed_reply_first(interest_database):
    assert interest_database.upsert_tenant("dietikon", {})
    header = sdat_replies.read_header(SAMPLE)
    earlier = RECEIVED - timedelta(days=30)
    for index in range(2):
        assert ledger.record_reply(
            territory="dietikon",
            kind=sdat_replies.MODEL_ERROR,
            reason="E14",
            original=replace(header, document_id=f"FAILED-{index}"),
            received_at=earlier + timedelta(days=index),
            due_at=sdat_replies.due_at(earlier + timedelta(days=index)),
        )
    first, second = ledger.unsent_replies()
    # The earlier one failed more recently, so retry order would skip it.
    assert ledger.mark_failed(second.id, "rejected", sdat_replies.PENDING)
    assert ledger.mark_failed(first.id, "rejected", sdat_replies.PENDING)
    assert _record(header) is True

    (only,) = ledger.unsent_replies(limit=1)

    assert only.original.document_id == "FAILED-0"


def test_a_retried_reply_gets_its_first_publish_check_early(interest_database):
    assert interest_database.upsert_tenant("dietikon", {})
    header = sdat_replies.read_header(SAMPLE)
    assert _record(header) is True
    (reply,) = ledger.unsent_replies()
    assert ledger.mark_failed(reply.id, "rejected", sdat_replies.PENDING)

    assert ledger.mark_publishing(reply.id, sdat_replies.FAILED)

    with interest_database.get_connection() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT last_checked_at FROM sdat_replies WHERE id = %s", (reply.id,)
        )
        assert cur.fetchone()["last_checked_at"] is None


def test_repeated_passes_check_every_publishing_reply_in_turn(interest_database):
    assert interest_database.upsert_tenant("dietikon", {})
    header = sdat_replies.read_header(SAMPLE)
    for index in range(3):
        _record(replace(header, document_id=f"STUCK-{index}"))
    for reply in ledger.unsent_replies():
        assert ledger.mark_publishing(reply.id, sdat_replies.PENDING)

    seen = [reply.id for _ in range(3) for reply in ledger.unsent_replies(limit=1)]

    assert len(set(seen)) == 3


def test_a_publishing_row_locked_elsewhere_does_not_stall_pending_sends(
    interest_database,
):
    from concurrent.futures import ThreadPoolExecutor, wait

    assert interest_database.upsert_tenant("dietikon", {})
    header = sdat_replies.read_header(SAMPLE)
    _record(replace(header, document_id="HELD"))
    (held,) = ledger.unsent_replies()
    assert ledger.mark_publishing(held.id, sdat_replies.PENDING)
    _record(replace(header, document_id="WAITING"))

    pool = ThreadPoolExecutor(1)
    try:
        with interest_database.get_connection() as conn, conn.cursor() as cur:
            # An operator session holds the publishing row while it settles it.
            cur.execute(
                "SELECT id FROM sdat_replies WHERE id = %s FOR UPDATE", (held.id,)
            )
            pass_ = pool.submit(ledger.unsent_replies)
            done, _ = wait([pass_], timeout=10)
        # Leaving the block released the lock, so a stalled pass finishes now.
        replies = pass_.result()
    finally:
        pool.shutdown(wait=True)

    assert done, "the send pass waited on the locked publishing row"
    assert [reply.state for reply in replies] == [sdat_replies.PENDING]


def test_release_migration_repairs_a_reply_table_from_the_previous_revision(
    interest_database,
):
    from store.schema_migrations import SCHEMA_REVISION, apply_migrations

    def has_column():
        with interest_database.get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT count(*) AS n FROM information_schema.columns"
                " WHERE table_name = 'sdat_replies' AND column_name = 'last_checked_at'"
            )
            return cur.fetchone()["n"] == 1

    with interest_database.get_connection() as conn:
        apply_migrations(conn, "public")
    with interest_database.get_connection() as conn, conn.cursor() as cur:
        cur.execute("ALTER TABLE sdat_replies DROP COLUMN last_checked_at")
        cur.execute(
            "UPDATE openleg_schema_revision SET revision = %s",
            (SCHEMA_REVISION - 1,),
        )
    assert not has_column()

    with interest_database.get_connection() as conn:
        apply_migrations(conn, "public")

    assert has_column()


def test_migration_adds_last_checked_at_to_an_earlier_reply_table(interest_database):
    with interest_database.get_connection() as conn, conn.cursor() as cur:
        cur.execute("ALTER TABLE sdat_replies DROP COLUMN last_checked_at")
    interest_database.create_tables()

    assert interest_database.upsert_tenant("dietikon", {})
    assert _record(sdat_replies.read_header(SAMPLE)) is True
    (reply,) = ledger.unsent_replies()
    assert reply.state == sdat_replies.PENDING
