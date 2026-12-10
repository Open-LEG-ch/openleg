# SPDX-License-Identifier: AGPL-3.0-or-later
"""Ledger of SDAT protocol replies OpenLEG owes as a receiver.

One row per (territory, original sender, original DocumentID, reply kind).
Recording the same reply again changes nothing, so reruns of an import and
retries of a send stay idempotent. Rows hold header identifiers only.
"""

from sdat_replies import (
    FAILED,
    MANUAL,
    PENDING,
    PUBLISHING,
    SENT,
    SYNTAX_ERROR,
    ReceivedHeader,
    Reply,
)


def _get_connection():
    import database

    return database.get_connection()


def record_reply(
    *, territory, kind, reason, original, received_at, due_at, fingerprint=None
) -> bool:
    """Insert one owed reply. Return False when it was already recorded.

    A syntax-error case has no readable header and goes straight to manual
    handling. It is keyed by ``fingerprint``, the SHA-256 of the delivered
    bytes, so a re-download of the same file adds no second row and two
    different files received at the same time keep a row each.
    """
    if original is None:
        if not fingerprint:
            raise ValueError("an unreadable delivery needs its fingerprint")
        values = (None, None, None, None, None, None, None, False)
        identity = f"unreadable:{fingerprint}"
    else:
        values = (
            original.sender_eic,
            original.sender_role,
            original.receiver_eic,
            original.receiver_role,
            original.document_type,
            original.created_at,
            original.business_domain,
            original.acceptance_requested,
        )
        identity = original.document_id
    state = MANUAL if kind == SYNTAX_ERROR else PENDING
    with _get_connection() as conn, conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO sdat_replies
                (territory, kind, reason, state, original_document_id,
                 original_sender_eic, original_sender_role,
                 original_receiver_eic, original_receiver_role,
                 original_document_type, original_created_at,
                 business_domain, acceptance_requested, received_at, due_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT DO NOTHING
            RETURNING id
            """,
            (territory, kind, reason, state, identity, *values, received_at, due_at),
        )
        return cur.fetchone() is not None


def _reply(row) -> Reply:
    return Reply(
        id=row["id"],
        territory=row["territory"],
        kind=row["kind"],
        reason=row["reason"],
        original=ReceivedHeader(
            sender_eic=row["original_sender_eic"],
            sender_role=row["original_sender_role"],
            receiver_eic=row["original_receiver_eic"],
            receiver_role=row["original_receiver_role"],
            document_id=row["original_document_id"],
            document_type=row["original_document_type"],
            created_at=row["original_created_at"],
            business_domain=row["business_domain"],
            acceptance_requested=row["acceptance_requested"],
        ),
        received_at=row["received_at"],
        due_at=row["due_at"],
        state=row["state"],
        attempts=row["attempts"],
    )


def unsent_replies(limit: int = 200) -> list[Reply]:
    """Pending, failed and publishing replies, oldest deadline first."""
    with _get_connection() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT * FROM sdat_replies
            WHERE state IN (%s, %s, %s)
            ORDER BY due_at, id
            LIMIT %s
            """,
            (PENDING, FAILED, PUBLISHING, limit),
        )
        return [_reply(row) for row in cur.fetchall()]


def mark_publishing(reply_id: int) -> None:
    """Commit, before the final rename, that the reply may now be delivered."""
    with _get_connection() as conn, conn.cursor() as cur:
        cur.execute(
            """
            UPDATE sdat_replies
            SET state = %s, attempts = attempts + 1, last_error = NULL
            WHERE id = %s AND state IN (%s, %s)
            """,
            (PUBLISHING, reply_id, PENDING, FAILED),
        )


def mark_sent(reply_id: int, remote_name: str) -> None:
    with _get_connection() as conn, conn.cursor() as cur:
        cur.execute(
            """
            UPDATE sdat_replies
            SET state = %s, remote_name = %s, sent_at = clock_timestamp(),
                attempts = CASE WHEN state = %s THEN attempts
                                ELSE attempts + 1 END,
                last_error = NULL
            WHERE id = %s AND state IN (%s, %s, %s)
            """,
            (SENT, remote_name, PUBLISHING, reply_id, PENDING, FAILED, PUBLISHING),
        )


def mark_manual(reply_id: int, error_code: str) -> None:
    """Hand an unconfirmed publish to an operator instead of sending again."""
    with _get_connection() as conn, conn.cursor() as cur:
        cur.execute(
            """
            UPDATE sdat_replies
            SET state = %s, last_error = %s
            WHERE id = %s AND state = %s
            """,
            (MANUAL, error_code[:64], reply_id, PUBLISHING),
        )


def mark_failed(reply_id: int, error_code: str) -> None:
    with _get_connection() as conn, conn.cursor() as cur:
        cur.execute(
            """
            UPDATE sdat_replies
            SET state = %s, attempts = attempts + 1, last_error = %s
            WHERE id = %s AND state IN (%s, %s)
            """,
            (FAILED, error_code[:64], reply_id, PENDING, FAILED),
        )


def reply_summary(now) -> dict:
    """Counts per state, overdue unsent replies, and the oldest overdue ones."""
    with _get_connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT state, COUNT(*) AS n FROM sdat_replies GROUP BY state")
        counts = {state: 0 for state in (PENDING, PUBLISHING, SENT, FAILED, MANUAL)}
        counts.update({row["state"]: row["n"] for row in cur.fetchall()})
        cur.execute(
            """
            SELECT id, territory, kind, state, original_document_id,
                   original_sender_eic, due_at, attempts, last_error
            FROM sdat_replies
            WHERE state IN (%s, %s, %s, %s) AND due_at < %s
            ORDER BY due_at, id
            LIMIT 50
            """,
            (PENDING, PUBLISHING, FAILED, MANUAL, now),
        )
        overdue = [dict(row) for row in cur.fetchall()]
        cur.execute(
            """
            SELECT COUNT(*) AS n FROM sdat_replies
            WHERE state IN (%s, %s, %s, %s) AND due_at < %s
            """,
            (PENDING, PUBLISHING, FAILED, MANUAL, now),
        )
        counts["overdue"] = cur.fetchone()["n"]
    return {"counts": counts, "overdue": overdue}


class DatabaseReplyStore:
    """The ledger as the object ``sdat_replies`` functions expect."""

    record_reply = staticmethod(record_reply)
    unsent_replies = staticmethod(unsent_replies)
    mark_publishing = staticmethod(mark_publishing)
    mark_sent = staticmethod(mark_sent)
    mark_failed = staticmethod(mark_failed)
    mark_manual = staticmethod(mark_manual)
    reply_summary = staticmethod(reply_summary)
