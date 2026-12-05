# SPDX-License-Identifier: AGPL-3.0-or-later
"""Outbound email queue repository.

Repository module for the outbound email queue domain: schedule emails for the
``scheduled_emails`` table, transition dispatch state (pending/sent/failed/
cancelled), and return queue statistics. The connection seam is resolved via
``database.get_connection`` at call time so existing tests that
``monkeypatch.setattr(database, "get_connection", ...)`` keep working
unchanged and ``database`` can re-export these functions for legacy callers.

Data hygiene (#519): the recipient address is scrubbed the moment its need
ends (sent, cancelled). Delivery failures return the entry to the queue until
``MAX_EMAIL_ATTEMPTS`` is reached, then the entry is terminal. Terminal rows
are deleted by ``cleanup_finished_emails`` after ``EMAIL_QUEUE_RETENTION_DAYS``
(90 days: wide enough for billing disputes and mail-provider bounce
diagnostics; sent and cancelled rows carry no address by then).
Sequence mail is bound to buildings by a cascading FK. Public requests enter
the same queue independently of whether a building or account exists.
Terminal public jobs carry no address, source or intake payload.
"""

import logging
from contextlib import contextmanager

from psycopg2.extras import Json

logger = logging.getLogger(__name__)

MAX_EMAIL_ATTEMPTS = 3
EMAIL_QUEUE_RETENTION_DAYS = 90
MAX_PENDING_PUBLIC_EMAILS = 2_000
MAX_PENDING_PUBLIC_EMAILS_PER_SOURCE = 20
PUBLIC_EMAIL_MAX_AGE_HOURS = 24


def _get_connection():
    import database

    return database.get_connection()


# === Email Queue Operations ===


def schedule_email(
    building_id: str, email: str, template_key: str, send_at_timestamp: float
) -> bool:
    """Schedule an email for future delivery."""
    try:
        with _get_connection() as conn:
            with conn.cursor() as cur:
                # Skip if same template already scheduled/sent for this building
                cur.execute(
                    """
                    SELECT id FROM scheduled_emails
                    WHERE building_id = %s AND template_key = %s AND status IN ('pending', 'sent')
                """,
                    (building_id, template_key),
                )
                if cur.fetchone():
                    return False
                cur.execute(
                    """
                    INSERT INTO scheduled_emails (building_id, email, template_key, send_at)
                    VALUES (%s, %s, %s, to_timestamp(%s))
                """,
                    (building_id, email, template_key, send_at_timestamp),
                )
                return True
    except Exception as e:
        logger.error(f"[DB] Error scheduling email: {e}")
        return False


def get_pending_emails(limit: int = 50) -> list[dict]:
    """Get emails ready to send (send_at <= now, status = pending)."""
    try:
        with _get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                """
                    SELECT se.id, se.building_id, se.email, se.template_key, se.send_at,
                           b.address, b.lat, b.lon, b.plz, b.preferred_locale
                    FROM scheduled_emails se
                    JOIN buildings b ON se.building_id = b.building_id
                    WHERE se.status = 'pending' AND se.send_at <= CURRENT_TIMESTAMP
                    ORDER BY se.send_at ASC
                    LIMIT %s
                """,
                (limit,),
            )
            return [dict(row) for row in cur.fetchall()]
    except Exception as e:
        logger.error(f"[DB] Error getting pending emails: {e}")
        return []


def mark_email_sent(email_id: int) -> bool:
    """Mark a scheduled email as sent and scrub its recipient address."""
    try:
        with _get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                """
                    UPDATE scheduled_emails
                    SET status = 'sent', sent_at = CURRENT_TIMESTAMP, email = %s
                    WHERE id = %s
                """,
                ("", email_id),
            )
            return cur.rowcount > 0
    except Exception as e:
        logger.error(f"[DB] Error marking email sent: {e}")
        return False


def mark_email_failed(email_id: int, error: str) -> bool:
    """Record a delivery failure: back to pending until the attempt bound,
    then terminal."""
    try:
        with _get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                """
                    UPDATE scheduled_emails
                    SET retry_count = retry_count + 1, error_message = %s
                    WHERE id = %s
                    RETURNING retry_count
                """,
                (error, email_id),
            )
            row = cur.fetchone()
            if row is None:
                return False
            if row["retry_count"] >= MAX_EMAIL_ATTEMPTS:
                cur.execute(
                    """
                        UPDATE scheduled_emails
                        SET status = 'failed'
                        WHERE id = %s
                    """,
                    (email_id,),
                )
            else:
                cur.execute(
                    """
                        UPDATE scheduled_emails
                        SET status = 'pending'
                        WHERE id = %s
                    """,
                    (email_id,),
                )
            return True
    except Exception as e:
        logger.error(f"[DB] Error marking email failed: {e}")
        return False


def cancel_emails_for_building(building_id: str) -> int:
    """Cancel all pending emails for a building (e.g. on unsubscribe) and
    scrub their addresses."""
    try:
        with _get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                """
                    UPDATE scheduled_emails
                    SET status = 'cancelled', email = %s
                    WHERE building_id = %s AND status = 'pending'
                """,
                ("", building_id),
            )
            return cur.rowcount
    except Exception as e:
        logger.error(f"[DB] Error cancelling emails: {e}")
        return 0


def cleanup_finished_emails(retention_days: int = EMAIL_QUEUE_RETENTION_DAYS) -> int:
    """Delete terminal rows older than the retention horizon."""
    try:
        with _get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                """
                    DELETE FROM scheduled_emails
                    WHERE status IN ('sent', 'failed', 'cancelled')
                      AND COALESCE(sent_at, created_at)
                          < CURRENT_TIMESTAMP - make_interval(days => %s)
                """,
                (retention_days,),
            )
            return cur.rowcount
    except Exception as e:
        logger.error(f"[DB] Error cleaning up emails: {e}")
        return 0


def get_email_stats() -> dict:
    """Get email queue statistics."""
    try:
        with _get_connection() as conn, conn.cursor() as cur:
            cur.execute("""
                    SELECT status, COUNT(*) as count
                    FROM scheduled_emails
                    GROUP BY status
                """)
            stats = {}
            for row in cur.fetchall():
                stats[row["status"]] = row["count"]
            return stats
    except Exception as e:
        logger.error(f"[DB] Error getting email stats: {e}")
        return {}


def _expire_public_emails(cur):
    cur.execute(
        """
        WITH expired AS (
            SELECT id
            FROM scheduled_emails
            WHERE status = 'pending' AND public_payload IS NOT NULL
              AND created_at <= statement_timestamp() - make_interval(hours => %s)
            ORDER BY id
            FOR UPDATE
        )
        UPDATE scheduled_emails AS job
        SET status = CASE WHEN public_dispatch_claimed THEN 'failed' ELSE 'cancelled' END,
            error_message = CASE WHEN public_dispatch_claimed
                                 THEN 'Public mail delivery outcome unknown' END,
            email = '', public_payload = NULL, public_source = NULL,
            public_dispatch_claimed = FALSE
        FROM expired
        WHERE job.id = expired.id
        """,
        (PUBLIC_EMAIL_MAX_AGE_HOURS,),
    )


def schedule_public_email(purpose, email, payload, *, source):
    """Admit a public job without looking up its recipient or matching jobs."""
    with _get_connection() as conn, conn.cursor() as cur:
        # Serialize admissions so concurrent requests cannot exceed either cap.
        cur.execute(
            "SELECT pg_advisory_xact_lock(615529225, hashtext(current_schema()))"
        )
        _expire_public_emails(cur)
        cur.execute(
            """
            INSERT INTO scheduled_emails (
                email, template_key, send_at, created_at, public_payload, public_source
            )
            SELECT %s, %s, statement_timestamp(), statement_timestamp(), %s, %s
            FROM scheduled_emails
            WHERE status = 'pending' AND public_payload IS NOT NULL
            HAVING COUNT(*) < %s AND COUNT(*) FILTER (WHERE public_source = %s) < %s
            """,
            (
                email,
                purpose,
                Json(payload),
                source,
                MAX_PENDING_PUBLIC_EMAILS,
                source,
                MAX_PENDING_PUBLIC_EMAILS_PER_SOURCE,
            ),
        )


def scope_municipality_mail(email_id, payload):
    """Persist the current municipality before attempting delivery."""
    with _get_connection() as conn, conn.cursor() as cur:
        prepare_public_email(cur, email_id, "municipality_access", payload)


def _ready_public_emails(limit):
    with _get_connection() as conn, conn.cursor() as cur:
        _expire_public_emails(cur)
        # Keep a ready lookup ahead of a deferred one. Preserve the newest
        # admission time and the most attempts made by any merged job.
        cur.execute(
            """
            WITH ranked AS (
                SELECT id, FIRST_VALUE(id) OVER lookup AS kept_id,
                       MAX(created_at) OVER matching AS latest_created_at,
                       MAX(retry_count) OVER matching AS max_retry_count,
                       COUNT(*) OVER matching AS match_count
                FROM scheduled_emails
                WHERE status = 'pending' AND NOT public_dispatch_claimed
                  AND public_payload ? 'locale' AND public_payload - 'locale' = '{}'::jsonb
                WINDOW matching AS (PARTITION BY template_key, LOWER(email), public_payload),
                       lookup AS (
                           matching
                           ORDER BY (send_at <= CURRENT_TIMESTAMP) DESC,
                                    created_at DESC, retry_count, id DESC
                       )
            ), refreshed AS (
                UPDATE scheduled_emails AS job
                SET created_at = ranked.latest_created_at, retry_count = ranked.max_retry_count
                FROM ranked
                WHERE job.id = ranked.id AND ranked.id = ranked.kept_id
                  AND ranked.match_count > 1 AND job.status = 'pending'
                RETURNING job.id, job.created_at, job.retry_count
            ), duplicates AS (
                UPDATE scheduled_emails AS job
                SET status = 'cancelled', email = '', public_payload = NULL, public_source = NULL
                FROM ranked
                WHERE job.id = ranked.id AND ranked.id <> ranked.kept_id
                  AND job.status = 'pending'
                  AND EXISTS (SELECT 1 FROM refreshed WHERE refreshed.id = ranked.kept_id)
                RETURNING job.id
            )
            SELECT job.id, email, template_key, public_payload,
                   COALESCE(refreshed.retry_count, job.retry_count) AS retry_count,
                   COALESCE(refreshed.created_at, job.created_at) AS created_at,
                   public_dispatch_claimed
            FROM scheduled_emails AS job
            LEFT JOIN refreshed ON refreshed.id = job.id
            WHERE public_payload IS NOT NULL AND status = 'pending'
              AND send_at <= CURRENT_TIMESTAMP
              AND NOT EXISTS (SELECT 1 FROM duplicates WHERE duplicates.id = job.id)
            ORDER BY send_at, job.id
            LIMIT %s
            """,
            (limit,),
        )
        return cur.fetchall()


@contextmanager
def pending_public_emails(limit=20):
    """Serialize public dispatch across cron callers for this schema.

    The lock lives on a separate transaction. Queue maintenance commits
    before dispatch so intake never waits on these row locks during SMTP.
    """
    with _get_connection() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT pg_try_advisory_xact_lock(615529224, hashtext(current_schema())) AS acquired"
        )
        yield _ready_public_emails(limit) if cur.fetchone()["acquired"] else []


def prepare_public_email(cur, email_id, purpose, payload):
    """Replace registration details with a delivery reference in the intake transaction."""
    cur.execute(
        """
        UPDATE scheduled_emails SET template_key = %s, public_payload = %s
        WHERE id = %s AND status = 'pending'
        """,
        (purpose, Json(payload), email_id),
    )
    if cur.rowcount != 1:
        raise RuntimeError("Public mail job expired before preparation")


def claim_public_dispatch(email_id):
    """Persist the SMTP handoff before submitting the prepared message."""
    with _get_connection() as conn, conn.cursor() as cur:
        cur.execute(
            """
            UPDATE scheduled_emails SET public_dispatch_claimed = TRUE
            WHERE id = %s AND status = 'pending' AND NOT public_dispatch_claimed
            """,
            (email_id,),
        )
        if cur.rowcount != 1:
            raise RuntimeError("Public mail dispatch claim unavailable")


def _hand_off_next_municipality(cur, email_id):
    """Queue the next municipality now instead of behind a pending retry."""
    cur.execute(
        """
        WITH job AS (
            SELECT email, template_key, created_at, public_payload, public_source
            FROM scheduled_emails
            WHERE id = %s AND status = 'pending'
              AND template_key = 'municipality_access'
              AND jsonb_array_length(public_payload->'remaining_municipality_ids') > 0
        ), handed_off AS (
            INSERT INTO scheduled_emails
                (email, template_key, created_at, public_payload, public_source, send_at)
            SELECT email, template_key, created_at,
                   public_payload || jsonb_build_object(
                       'municipality_id', public_payload->'remaining_municipality_ids'->0,
                       'remaining_municipality_ids',
                       (public_payload->'remaining_municipality_ids') - 0
                   ),
                   public_source, statement_timestamp()
            FROM job
            WHERE (
                SELECT COUNT(*) < %s
                       AND COUNT(*) FILTER (WHERE pending.public_source = job.public_source) < %s
                FROM scheduled_emails AS pending
                WHERE pending.status = 'pending' AND pending.public_payload IS NOT NULL
            )
            RETURNING id
        )
        UPDATE scheduled_emails
        SET public_payload = public_payload - 'remaining_municipality_ids'
        WHERE id = %s AND EXISTS (SELECT 1 FROM handed_off)
        """,
        (
            email_id,
            MAX_PENDING_PUBLIC_EMAILS,
            MAX_PENDING_PUBLIC_EMAILS_PER_SOURCE,
            email_id,
        ),
    )


def finish_public_email(email_id, outcome):
    """Apply the existing retry bound and scrub every terminal public job."""
    with _get_connection() as conn, conn.cursor() as cur:
        if outcome == "deferred":
            cur.execute(
                """
                UPDATE scheduled_emails
                SET send_at = CURRENT_TIMESTAMP + INTERVAL '1 hour',
                    status = CASE WHEN created_at > CURRENT_TIMESTAMP - make_interval(hours => %s)
                                  THEN 'pending' ELSE 'failed' END
                WHERE id = %s AND status = 'pending'
                """,
                (PUBLIC_EMAIL_MAX_AGE_HOURS, email_id),
            )
        elif outcome == "failed":
            # Admissions count pending jobs under this lock. Take it before the
            # row lock so the hand-off below stays within both caps.
            cur.execute(
                "SELECT pg_advisory_xact_lock(615529225, hashtext(current_schema()))"
            )
            cur.execute(
                """
                UPDATE scheduled_emails
                SET retry_count = retry_count + 1, public_dispatch_claimed = FALSE,
                    send_at = CURRENT_TIMESTAMP,
                    error_message = 'Public mail processing failed',
                    status = CASE WHEN retry_count + 1 < %s
                                  THEN 'pending' ELSE 'failed' END
                WHERE id = %s AND status = 'pending'
                """,
                (MAX_EMAIL_ATTEMPTS, email_id),
            )
            _hand_off_next_municipality(cur, email_id)
        elif outcome == "uncertain":
            cur.execute(
                """
                UPDATE scheduled_emails
                SET status = 'failed', error_message = 'Public mail delivery outcome unknown'
                WHERE id = %s AND status = 'pending'
                """,
                (email_id,),
            )
        else:
            # Intake can expire a claim while SMTP is in flight. A confirmed
            # acceptance still settles that claim without restoring its payload.
            cur.execute(
                """
                UPDATE scheduled_emails
                SET status = %s, sent_at = CURRENT_TIMESTAMP, error_message = NULL
                WHERE id = %s AND (status = 'pending' OR %s = 'sent')
                """,
                (outcome, email_id, outcome),
            )
        # Reuse the finished delivery's slot. The next municipality has an
        # independent SMTP handoff and retry count and shares the intake expiry.
        cur.execute(
            """
            INSERT INTO scheduled_emails
                (email, template_key, created_at, public_payload, public_source, send_at)
            SELECT email, template_key, created_at,
                   public_payload || jsonb_build_object(
                       'municipality_id', public_payload->'remaining_municipality_ids'->0,
                       'remaining_municipality_ids', (public_payload->'remaining_municipality_ids') - 0
                   ),
                   public_source, statement_timestamp()
            FROM scheduled_emails
            WHERE id = %s AND status <> 'pending'
              AND template_key = 'municipality_access'
              AND jsonb_array_length(public_payload->'remaining_municipality_ids') > 0
              AND created_at > statement_timestamp() - make_interval(hours => %s)
            """,
            (email_id, PUBLIC_EMAIL_MAX_AGE_HOURS),
        )
        cur.execute(
            """
            UPDATE scheduled_emails
            SET email = '', public_payload = NULL, public_source = NULL, public_dispatch_claimed = FALSE
            WHERE id = %s AND status <> 'pending'
            """,
            (email_id,),
        )
