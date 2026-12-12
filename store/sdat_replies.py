# SPDX-License-Identifier: AGPL-3.0-or-later
"""Ledger of SDAT protocol replies OpenLEG owes as a receiver.

One row per (territory, original sender, original DocumentID, reply kind).
Recording the same reply again changes nothing, so reruns of an import and
retries of a send stay idempotent. Rows hold header identifiers only.
"""

import contextlib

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


@contextlib.contextmanager
def _connection(conn=None):
    """A pooled connection, or ``conn`` with its own commit per call."""
    if conn is None:
        with _get_connection() as pooled:
            yield pooled
        return
    try:
        yield conn
        conn.commit()
    except Exception:
        if not conn.closed:
            conn.rollback()
        raise


def record_reply(
    *,
    territory,
    kind,
    reason,
    original,
    received_at,
    due_at,
    fingerprint=None,
    conn=None,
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
    with _connection(conn) as db, db.cursor() as cur:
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


def _by_deadline(row):
    return row["due_at"], row["id"]


def unsent_replies(limit: int = 200, *, conn=None) -> list[Reply]:
    """Replies to send, then publishing replies to check, each batch bounded.

    Pending and failed replies share the send batch. A quarter of it is
    kept for failed replies, least recently attempted first, and the rest
    for pending ones, oldest deadline first; slots one side leaves unused go
    to the other. A batch of fewer than four follows the deadline alone. So replies
    that keep failing never take every slot, and a steady stream of new
    replies never stops older failed ones from being retried. Publishing
    replies form their own batch, least recently checked first, and are
    stamped as checked when selected, so unconfirmed rows that stay
    publishing never hold back a reply still to send, and repeated passes
    reach every publishing row in turn. A publishing row another session
    holds, such as an operator settling it, waits for a later pass.
    """
    with _connection(conn) as db, db.cursor() as cur:
        if limit < 4:
            # Too small to split: the earliest deadlines go first.
            cur.execute(
                """
                SELECT * FROM sdat_replies
                WHERE state IN (%s, %s)
                ORDER BY due_at, id
                LIMIT %s
                """,
                (PENDING, FAILED, limit),
            )
            chosen = cur.fetchall()
        else:
            # Failed replies take turns: least recently attempted first.
            orders = {
                PENDING: "due_at, id",
                FAILED: "last_checked_at NULLS FIRST, due_at, id",
            }
            by_state = {}
            for state, order in orders.items():
                cur.execute(
                    f"SELECT * FROM sdat_replies WHERE state = %s "
                    f"ORDER BY {order} LIMIT %s",
                    (state, limit),
                )
                by_state[state] = cur.fetchall()
            pending, failed = by_state[PENDING], by_state[FAILED]
            retries = min(len(failed), limit // 4)
            first = pending[: limit - retries]
            chosen = [*first, *failed[: limit - len(first)]]
        to_send = sorted(chosen, key=_by_deadline)
        cur.execute(
            """
            UPDATE sdat_replies
            SET last_checked_at = clock_timestamp()
            WHERE id IN (
                SELECT id FROM sdat_replies
                WHERE state = %s
                ORDER BY last_checked_at NULLS FIRST, id
                LIMIT %s
                FOR UPDATE SKIP LOCKED
            )
            RETURNING *
            """,
            (PUBLISHING, limit),
        )
        to_check = sorted(cur.fetchall(), key=lambda row: row["id"])
        return [_reply(row) for row in (*to_send, *to_check)]


# Every transition below is compare-and-set: it names the state the caller
# read and returns False when the row has moved on, so the caller can stop
# before touching the server.


def _transition(sql: str, params: tuple, conn=None) -> bool:
    with _connection(conn) as db, db.cursor() as cur:
        cur.execute(sql, params)
        return cur.rowcount == 1


def mark_publishing(reply_id: int, expected: str, *, conn=None) -> bool:
    """Commit, before the final rename, that the reply may now be delivered."""
    if expected not in (PENDING, FAILED):
        return False
    return _transition(
        """
        UPDATE sdat_replies
        SET state = %s, attempts = attempts + 1, last_error = NULL,
            last_checked_at = NULL
        WHERE id = %s AND state = %s
        """,
        (PUBLISHING, reply_id, expected),
        conn,
    )


def mark_sent(reply_id: int, remote_name: str, expected: str, *, conn=None) -> bool:
    if expected not in (PENDING, FAILED, PUBLISHING):
        return False
    return _transition(
        """
        UPDATE sdat_replies
        SET state = %s, remote_name = %s, sent_at = clock_timestamp(),
            attempts = CASE WHEN state = %s THEN attempts
                            ELSE attempts + 1 END,
            last_error = NULL
        WHERE id = %s AND state = %s
        """,
        (SENT, remote_name, PUBLISHING, reply_id, expected),
        conn,
    )


def mark_unconfirmed(reply_id: int, error_code: str, *, conn=None) -> bool:
    """Flag a publishing reply whose final file was not confirmed.

    The reply stays publishing: only an operator, or a later listing that
    shows the file, settles it. The flag puts it in the summary's
    ``needs_attention`` list.
    """
    return _transition(
        """
        UPDATE sdat_replies
        SET last_error = %s
        WHERE id = %s AND state = %s
        """,
        (error_code[:64], reply_id, PUBLISHING),
        conn,
    )


def mark_failed(reply_id: int, error_code: str, expected: str, *, conn=None) -> bool:
    if expected not in (PENDING, FAILED):
        return False
    return _transition(
        """
        UPDATE sdat_replies
        SET state = %s, attempts = attempts + 1, last_error = %s,
            last_checked_at = clock_timestamp()
        WHERE id = %s AND state = %s
        """,
        (FAILED, error_code[:64], reply_id, expected),
        conn,
    )


# One send pass at a time across all workers sharing the database.
SEND_LOCK_KEY = 0x5D470313


class PassReplyStore:
    """The ledger on the connection that holds the send lock.

    Every call commits on that connection, so a pass needs no second pooled
    connection and no transaction stays open while the FTP channel is used.
    """

    def __init__(self, conn):
        self._conn = conn

    def unsent_replies(self, limit: int = 200) -> list[Reply]:
        return unsent_replies(limit, conn=self._conn)

    def mark_publishing(self, reply_id, expected) -> bool:
        return mark_publishing(reply_id, expected, conn=self._conn)

    def mark_sent(self, reply_id, remote_name, expected) -> bool:
        return mark_sent(reply_id, remote_name, expected, conn=self._conn)

    def mark_failed(self, reply_id, error_code, expected) -> bool:
        return mark_failed(reply_id, error_code, expected, conn=self._conn)

    def mark_unconfirmed(self, reply_id, error_code) -> bool:
        return mark_unconfirmed(reply_id, error_code, conn=self._conn)


@contextlib.contextmanager
def exclusive_pass():
    """Yield a ``PassReplyStore`` while this session holds the send lock.

    Yield None when another session holds it. The lock is a session advisory
    lock; a lost connection releases it. A connection that may still hold
    the lock after an error is closed, never returned to the pool.
    """
    with _get_connection() as conn:
        held = None
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT pg_try_advisory_lock(%s) AS held", (SEND_LOCK_KEY,))
                held = bool(cur.fetchone()["held"])
            conn.commit()
        except BaseException:
            if held is not False:
                conn.close()
            raise
        if not held:
            yield None
            return
        try:
            yield PassReplyStore(conn)
        finally:
            try:
                conn.rollback()
                with conn.cursor() as cur:
                    cur.execute("SELECT pg_advisory_unlock(%s)", (SEND_LOCK_KEY,))
                conn.commit()
            except BaseException:
                conn.close()
                raise


def reply_summary(now) -> dict:
    """Counts per state, overdue and unconfirmed replies, and the oldest of each.

    ``needs_attention`` lists publishing replies whose final file a pass
    could not confirm, whether due or not: no pass will settle them except
    by finding the file, so an operator checks the server.
    """
    with _get_connection() as conn, conn.cursor() as cur:
        # One snapshot, so the lists and counts agree with each other.
        cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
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
        cur.execute(
            """
            SELECT id, territory, kind, state, original_document_id,
                   original_sender_eic, due_at, attempts, last_error
            FROM sdat_replies
            WHERE state = %s AND last_error IS NOT NULL
            ORDER BY due_at, id
            LIMIT 50
            """,
            (PUBLISHING,),
        )
        attention = [dict(row) for row in cur.fetchall()]
        cur.execute(
            """
            SELECT COUNT(*) AS n FROM sdat_replies
            WHERE state = %s AND last_error IS NOT NULL
            """,
            (PUBLISHING,),
        )
        counts["needs_attention"] = cur.fetchone()["n"]
    return {"counts": counts, "overdue": overdue, "needs_attention": attention}


class DatabaseReplyStore:
    """The ledger as the object ``sdat_replies`` functions expect."""

    record_reply = staticmethod(record_reply)
    unsent_replies = staticmethod(unsent_replies)
    mark_publishing = staticmethod(mark_publishing)
    mark_sent = staticmethod(mark_sent)
    mark_failed = staticmethod(mark_failed)
    mark_unconfirmed = staticmethod(mark_unconfirmed)
    exclusive_pass = staticmethod(exclusive_pass)
    reply_summary = staticmethod(reply_summary)
