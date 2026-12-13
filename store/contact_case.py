# SPDX-License-Identifier: AGPL-3.0-or-later
"""Contact cases: one topic-form submission and the email exchange after it.

A case holds the topic, the submitter's name, email and locale, the topic's
structured fields, its status, the AgentMail thread identifier and the
confirmation delivery state. Its message log is append-only, and so is its
event log of closings and reopenings. The original
submission is the first entry, and every entry body is capped at
``MESSAGE_MAX_CHARS``.
"""

import json
import secrets
from contextlib import contextmanager
from datetime import UTC, datetime

# Closed cases are deleted this long after closing unless a directory fact
# cites them. Open and answered cases are never purged automatically.
CLOSED_CASE_RETENTION_MONTHS = 12
MESSAGE_MAX_CHARS = 10_000
STATUSES = ("open", "answered", "closed")
# Attention reasons an admin must act on; cleared by a full reply or closing.
BODY_UNAVAILABLE = "body_unavailable"
EVENT_ACTIONS = ("closed", "reopened")
CONFIRMATION_STATES = ("pending", "sending", "sent", "failed")
# A claim older than this belongs to an attempt that died mid-send.
CONFIRMATION_CLAIM_MINUTES = 10
# AgentMail forgets an idempotency key 24 hours after the send completes. An
# unlogged reply attempt keeps its target until the key has surely expired.
REPLY_ATTEMPT_HOURS = 25
_REFERENCE_PREFIX = "K-"


class ContactCaseStoreError(RuntimeError):
    """Contact case storage is unavailable."""


@contextmanager
def _cursor():
    import database

    try:
        with database.get_connection() as conn, conn.cursor() as cur:
            yield cur
    except Exception as exc:
        raise ContactCaseStoreError("Contact case storage unavailable") from exc


def create_tables(cur):
    cur.execute("""
        CREATE TABLE IF NOT EXISTS contact_cases (
            id BIGSERIAL PRIMARY KEY,
            reference TEXT NOT NULL UNIQUE,
            topic TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'open'
                CHECK (status IN ('open', 'answered', 'closed')),
            submitter_name TEXT NOT NULL,
            submitter_email TEXT NOT NULL,
            locale TEXT NOT NULL,
            fields JSONB NOT NULL DEFAULT '{}',
            form_nonce TEXT UNIQUE,
            thread_id TEXT,
            confirmation_state TEXT NOT NULL DEFAULT 'pending'
                CHECK (confirmation_state IN
                       ('pending', 'sending', 'sent', 'failed')),
            confirmation_message_id TEXT,
            confirmation_error TEXT,
            confirmation_attempted_at TIMESTAMPTZ,
            awaiting_since TIMESTAMPTZ,
            attention TEXT CHECK (attention IN ('body_unavailable')),
            answered_through_id BIGINT NOT NULL DEFAULT 0,
            created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
            closed_at TIMESTAMPTZ,
            CHECK ((status = 'closed') = (closed_at IS NOT NULL))
        );
        CREATE UNIQUE INDEX IF NOT EXISTS contact_cases_thread
            ON contact_cases (thread_id) WHERE thread_id IS NOT NULL;
        CREATE INDEX IF NOT EXISTS contact_cases_status_topic
            ON contact_cases (status, topic);
        CREATE TABLE IF NOT EXISTS contact_case_messages (
            id BIGSERIAL PRIMARY KEY,
            case_id BIGINT NOT NULL REFERENCES contact_cases ON DELETE CASCADE,
            direction TEXT NOT NULL CHECK (direction IN ('inbound', 'outbound')),
            sender TEXT NOT NULL,
            body TEXT NOT NULL CHECK (char_length(body) <= 10000),
            provider_message_id TEXT UNIQUE,
            occurred_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE INDEX IF NOT EXISTS contact_case_messages_case
            ON contact_case_messages (case_id, id);
        CREATE TABLE IF NOT EXISTS contact_case_events (
            id BIGSERIAL PRIMARY KEY,
            case_id BIGINT NOT NULL REFERENCES contact_cases ON DELETE CASCADE,
            action TEXT NOT NULL CHECK (action IN ('closed', 'reopened')),
            occurred_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE INDEX IF NOT EXISTS contact_case_events_case
            ON contact_case_events (case_id, id);
        CREATE TABLE IF NOT EXISTS contact_case_reply_attempts (
            id BIGSERIAL PRIMARY KEY,
            case_id BIGINT NOT NULL REFERENCES contact_cases ON DELETE CASCADE,
            body_hash TEXT NOT NULL,
            message_id TEXT NOT NULL,
            answered_through BIGINT NOT NULL,
            attempted_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
            logged_id BIGINT,
            UNIQUE (case_id, body_hash)
        );
    """)


def _cap(text):
    return str(text or "")[:MESSAGE_MAX_CHARS]


def _new_reference():
    return _REFERENCE_PREFIX + secrets.token_hex(5).upper()


def create_case(
    *, topic, submitter_name, submitter_email, locale, fields, message, form_nonce
):
    """Save a new open case with the submission as its first log entry.

    ``form_nonce`` makes a form token single-use: a second case with the same
    nonce is not saved, and the call returns None.
    """
    with _cursor() as cur:
        cur.execute(
            """
            INSERT INTO contact_cases
                (reference, topic, submitter_name, submitter_email, locale,
                 fields, form_nonce, awaiting_since)
            VALUES (%s, %s, %s, %s, %s, %s, %s, CURRENT_TIMESTAMP)
            ON CONFLICT (form_nonce) DO NOTHING
            RETURNING *
            """,
            (
                _new_reference(),
                topic,
                submitter_name,
                submitter_email,
                locale,
                json.dumps(fields),
                form_nonce,
            ),
        )
        row = cur.fetchone()
        if row is None:
            return None
        case = dict(row)
        cur.execute(
            """
            INSERT INTO contact_case_messages (case_id, direction, sender, body)
            VALUES (%s, 'inbound', %s, %s)
            """,
            (case["id"], submitter_email, _cap(message)),
        )
    return case


def case_by_nonce(form_nonce):
    """The case opened with this nonce, or None."""
    with _cursor() as cur:
        cur.execute("SELECT * FROM contact_cases WHERE form_nonce = %s", (form_nonce,))
        row = cur.fetchone()
    return dict(row) if row else None


def form_nonce_used(form_nonce):
    """True when a case was opened with this form token nonce."""
    with _cursor() as cur:
        cur.execute("SELECT 1 FROM contact_cases WHERE form_nonce = %s", (form_nonce,))
        return cur.fetchone() is not None


def get_case(case_id):
    with _cursor() as cur:
        cur.execute("SELECT * FROM contact_cases WHERE id = %s", (case_id,))
        row = cur.fetchone()
    return dict(row) if row else None


def list_cases(*, status=None, topic=None, limit=200):
    """Newest first; unanswered cases waiting longest come first."""
    with _cursor() as cur:
        cur.execute(
            """
            SELECT c.*, (SELECT count(*) FROM contact_case_messages m
                         WHERE m.case_id = c.id) AS message_count
            FROM contact_cases c
            WHERE (%(status)s::text IS NULL OR c.status = %(status)s)
              AND (%(topic)s::text IS NULL OR c.topic = %(topic)s)
            ORDER BY c.awaiting_since ASC NULLS LAST, c.created_at DESC
            LIMIT %(limit)s
            """,
            {"status": status, "topic": topic, "limit": limit},
        )
        return [dict(row) for row in cur.fetchall()]


def count_cases():
    """Case counts keyed by (topic, status)."""
    with _cursor() as cur:
        cur.execute(
            """
            SELECT topic, status, count(*) AS cases
            FROM contact_cases GROUP BY topic, status
            """
        )
        return {(row["topic"], row["status"]): row["cases"] for row in cur.fetchall()}


def list_events(case_id):
    with _cursor() as cur:
        cur.execute(
            """
            SELECT id, action, occurred_at
            FROM contact_case_events WHERE case_id = %s ORDER BY id
            """,
            (case_id,),
        )
        return [dict(row) for row in cur.fetchall()]


def list_messages(case_id):
    with _cursor() as cur:
        cur.execute(
            """
            SELECT id, direction, sender, body, occurred_at
            FROM contact_case_messages WHERE case_id = %s ORDER BY id
            """,
            (case_id,),
        )
        return [dict(row) for row in cur.fetchall()]


def claim_confirmation(case_id):
    """Take the case's single confirmation slot; False while another holds it."""
    with _cursor() as cur:
        cur.execute(
            """
            UPDATE contact_cases
            SET confirmation_state = 'sending',
                confirmation_attempted_at = CURRENT_TIMESTAMP,
                updated_at = CURRENT_TIMESTAMP
            WHERE id = %s
              AND (confirmation_state IN ('pending', 'failed')
                   OR (confirmation_state = 'sending'
                       AND confirmation_attempted_at
                           < CURRENT_TIMESTAMP - make_interval(mins => %s)))
            """,
            (case_id, CONFIRMATION_CLAIM_MINUTES),
        )
        return cur.rowcount == 1


def record_confirmation_sent(case_id, *, thread_id, message_id):
    with _cursor() as cur:
        cur.execute(
            """
            UPDATE contact_cases
            SET confirmation_state = 'sent', confirmation_error = NULL,
                confirmation_message_id = %s, thread_id = %s,
                confirmation_attempted_at = CURRENT_TIMESTAMP,
                updated_at = CURRENT_TIMESTAMP
            WHERE id = %s
            """,
            (message_id, thread_id, case_id),
        )
        return cur.rowcount == 1


def record_confirmation_failed(case_id, error):
    with _cursor() as cur:
        cur.execute(
            """
            UPDATE contact_cases
            SET confirmation_state = 'failed', confirmation_error = %s,
                confirmation_attempted_at = CURRENT_TIMESTAMP,
                updated_at = CURRENT_TIMESTAMP
            WHERE id = %s AND confirmation_state <> 'sent'
            """,
            (error, case_id),
        )
        return cur.rowcount == 1


def reply_target(case_id, answering=None):
    """The provider message a team reply answers and the log id it covers.

    ``answering`` is the newest log entry id the admin saw. The reply answers
    the latest provider message up to that entry, or up to the newest entry
    when no id is given. Returns ``(message_id, through_id)`` or None.
    """
    with _cursor() as cur:
        cur.execute(
            """
            WITH seen AS (
                SELECT COALESCE(
                    (SELECT max(id) FROM contact_case_messages
                     WHERE case_id = %(case)s
                       AND (%(answering)s::bigint IS NULL
                            OR id <= %(answering)s)),
                    0) AS through_id
            )
            SELECT seen.through_id, COALESCE(
                (SELECT provider_message_id FROM contact_case_messages
                 WHERE case_id = c.id AND provider_message_id IS NOT NULL
                   AND id <= seen.through_id
                 ORDER BY id DESC LIMIT 1),
                c.confirmation_message_id) AS message_id
            FROM contact_cases c, seen WHERE c.id = %(case)s
            """,
            {"case": case_id, "answering": answering},
        )
        row = cur.fetchone()
    if row is None or row["message_id"] is None:
        return None
    return row["message_id"], row["through_id"]


def begin_reply(case_id, body_hash, message_id, answered_through):
    """Start a reply attempt for one reply text, or resume the last one.

    ``message_id`` and ``answered_through`` are the target the admin's page
    resolves to now. Returns the attempt as a row with ``id``, ``message_id``,
    ``answered_through`` and ``logged_id``:

    - An unlogged attempt keeps its first target while its provider key may
      still live, so a retry is deduplicated even after the thread moved on.
      Resuming it counts as a new send attempt for its age.
    - A logged attempt means the reply already went out (``logged_id`` is
      set; nothing is to be sent) when the page predates the logged entry,
      or shows no inbound mail newer than what the attempt answered.
    - Otherwise, or ``REPLY_ATTEMPT_HOURS`` after the last send attempt, the
      attempt starts over with the current target and a new id.
    """
    with _cursor() as cur:
        cur.execute(
            """
            INSERT INTO contact_case_reply_attempts
                (case_id, body_hash, message_id, answered_through)
            VALUES (%s, %s, %s, %s)
            ON CONFLICT (case_id, body_hash) DO NOTHING
            RETURNING id, message_id, answered_through, logged_id
            """,
            (case_id, body_hash, message_id, answered_through),
        )
        row = cur.fetchone()
        if row is not None:
            return row
        cur.execute(
            """
            SELECT a.id, a.message_id, a.answered_through, a.logged_id,
                   a.attempted_at < CURRENT_TIMESTAMP
                                    - make_interval(hours => %(hours)s) AS expired,
                   EXISTS (
                       SELECT 1 FROM contact_case_messages m
                       WHERE m.case_id = a.case_id AND m.direction = 'inbound'
                         AND m.id > a.answered_through AND m.id <= %(through)s
                   ) AS newer_inbound
            FROM contact_case_reply_attempts a
            WHERE a.case_id = %(case)s AND a.body_hash = %(hash)s
            FOR UPDATE
            """,
            {
                "hours": REPLY_ATTEMPT_HOURS,
                "through": answered_through,
                "case": case_id,
                "hash": body_hash,
            },
        )
        row = cur.fetchone()
        if not row["expired"]:
            if row["logged_id"] is None:
                cur.execute(
                    """
                    UPDATE contact_case_reply_attempts
                    SET attempted_at = CURRENT_TIMESTAMP WHERE id = %s
                    """,
                    (row["id"],),
                )
                return row
            if answered_through < row["logged_id"] or not row["newer_inbound"]:
                return row
        cur.execute(
            """
            UPDATE contact_case_reply_attempts
            SET id = DEFAULT, message_id = %s, answered_through = %s,
                attempted_at = CURRENT_TIMESTAMP, logged_id = NULL
            WHERE case_id = %s AND body_hash = %s
            RETURNING id, message_id, answered_through, logged_id
            """,
            (message_id, answered_through, case_id, body_hash),
        )
        return cur.fetchone()


def record_reply(
    case_id, *, sender, body, provider_message_id, answered_through, attempt_id=None
):
    """Log a sent team reply; mark the case answered up to ``answered_through``.

    Inbound entries logged after the highest id any reply answered stay
    unanswered: the case remains open and waits since the oldest of them. A
    reply from an older page never lowers that id. A case closed while the
    reply was sending stays closed, but the sent reply is still logged. A
    reply already logged under the same provider message id is left as it is.
    The reply attempt ``attempt_id`` remembers the entry, unless a newer
    attempt replaced it.
    """
    with _cursor() as cur:
        # Lock first: the pending query below then sees every inbound entry
        # committed before the lock was granted.
        cur.execute(
            """
            SELECT status, GREATEST(answered_through_id, %s) AS through
            FROM contact_cases WHERE id = %s FOR UPDATE
            """,
            (answered_through, case_id),
        )
        row = cur.fetchone()
        if row is None:
            return False
        cur.execute(
            """
            SELECT id FROM contact_case_messages
            WHERE case_id = %s AND provider_message_id = %s
            """,
            (case_id, provider_message_id),
        )
        logged = cur.fetchone()
        if logged is not None:
            _attempt_logged(cur, attempt_id, logged["id"])
            return True
        if row["status"] == "closed":
            # Stay closed, but keep the boundary: a later reopening must not
            # count messages this reply already answered as waiting.
            cur.execute(
                "UPDATE contact_cases SET answered_through_id = %s WHERE id = %s",
                (row["through"], case_id),
            )
            entry = _insert_outbound(cur, case_id, sender, body, provider_message_id)
            _attempt_logged(cur, attempt_id, entry)
            return True
        through = row["through"]
        cur.execute(
            """
            SELECT min(occurred_at) AS oldest FROM contact_case_messages
            WHERE case_id = %s AND direction = 'inbound' AND id > %s
            """,
            (case_id, through),
        )
        oldest = cur.fetchone()["oldest"]
        cur.execute(
            """
            UPDATE contact_cases
            SET status = CASE WHEN %(oldest)s::timestamptz IS NULL
                              THEN 'answered' ELSE 'open' END,
                awaiting_since = %(oldest)s,
                attention = CASE WHEN %(oldest)s::timestamptz IS NULL
                                 THEN NULL ELSE attention END,
                answered_through_id = %(through)s,
                updated_at = CURRENT_TIMESTAMP
            WHERE id = %(case)s
            """,
            {"case": case_id, "through": through, "oldest": oldest},
        )
        entry = _insert_outbound(cur, case_id, sender, body, provider_message_id)
        _attempt_logged(cur, attempt_id, entry)
    return True


def _attempt_logged(cur, attempt_id, entry_id):
    if attempt_id is not None:
        cur.execute(
            "UPDATE contact_case_reply_attempts SET logged_id = %s WHERE id = %s",
            (entry_id, attempt_id),
        )


def _insert_outbound(cur, case_id, sender, body, provider_message_id):
    cur.execute(
        """
        INSERT INTO contact_case_messages
            (case_id, direction, sender, body, provider_message_id)
        VALUES (%s, 'outbound', %s, %s, %s)
        RETURNING id
        """,
        (case_id, sender, _cap(body), provider_message_id),
    )
    return cur.fetchone()["id"]


def _timestamp(value):
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            return datetime.now(UTC)
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
    return datetime.now(UTC)


def case_id_for_thread(thread_id):
    """The id of the case that owns a provider thread, or None."""
    if not isinstance(thread_id, str) or not thread_id:
        return None
    with _cursor() as cur:
        cur.execute("SELECT id FROM contact_cases WHERE thread_id = %s", (thread_id,))
        row = cur.fetchone()
    return row["id"] if row else None


def append_inbound(
    thread_id, *, sender, body, provider_message_id, received_at, attention=None
):
    """Thread an inbound email onto its case and set the case open.

    Returns the case id, or None when no case owns the thread. A repeated
    delivery of the same provider message appends nothing. ``attention``
    flags the case for an admin, for example when the body is missing.
    """
    if not isinstance(thread_id, str) or not thread_id:
        return None
    occurred_at = _timestamp(received_at)
    with _cursor() as cur:
        cur.execute(
            "SELECT id, status FROM contact_cases WHERE thread_id = %s FOR UPDATE",
            (thread_id,),
        )
        row = cur.fetchone()
        if row is None:
            return None
        case_id = row["id"]
        cur.execute(
            """
            INSERT INTO contact_case_messages
                (case_id, direction, sender, body, provider_message_id, occurred_at)
            VALUES (%s, 'inbound', %s, %s, %s, %s)
            ON CONFLICT (provider_message_id) DO NOTHING
            """,
            (
                case_id,
                _cap(sender),
                _cap(body),
                provider_message_id if isinstance(provider_message_id, str) else None,
                occurred_at,
            ),
        )
        if cur.rowcount == 1:
            cur.execute(
                """
                UPDATE contact_cases
                SET status = 'open', closed_at = NULL,
                    awaiting_since = COALESCE(awaiting_since, %s),
                    attention = COALESCE(%s, attention),
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = %s
                """,
                (occurred_at, attention, case_id),
            )
            if row["status"] == "closed":
                _log_event(cur, case_id, "reopened")
    return case_id


def _log_event(cur, case_id, action):
    cur.execute(
        "INSERT INTO contact_case_events (case_id, action) VALUES (%s, %s)",
        (case_id, action),
    )


class NewerInboundMessage(RuntimeError):
    """Inbound mail arrived after the entry the admin saw; the case stays open."""


def close_case(case_id, *, seen_through=None):
    """Close an open or answered case and log the closing on the case.

    ``seen_through`` is the newest log entry id the admin saw. When inbound
    mail was logged after it, the case is not closed and
    ``NewerInboundMessage`` is raised. Returns False when already closed.
    """
    with _cursor() as cur:
        # Lock first: the check below then sees every inbound entry committed
        # before the lock was granted.
        cur.execute(
            "SELECT status FROM contact_cases WHERE id = %s FOR UPDATE", (case_id,)
        )
        row = cur.fetchone()
        if row is None or row["status"] == "closed":
            return False
        if seen_through is not None:
            cur.execute(
                """
                SELECT 1 FROM contact_case_messages
                WHERE case_id = %s AND direction = 'inbound' AND id > %s
                LIMIT 1
                """,
                (case_id, seen_through),
            )
            newer = cur.fetchone() is not None
        else:
            newer = False
        if not newer:
            cur.execute(
                """
                UPDATE contact_cases
                SET status = 'closed', closed_at = CURRENT_TIMESTAMP,
                    awaiting_since = NULL, attention = NULL,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = %s
                """,
                (case_id,),
            )
            _log_event(cur, case_id, "closed")
    if newer:
        raise NewerInboundMessage
    return True


def cited_case_ids(cur, case_ids):
    """Return the ids among ``case_ids`` that a directory fact cites as evidence.

    The retention purge never deletes a cited case.
    """
    from store import vnb_process_directory

    return vnb_process_directory.cited_case_ids(cur, case_ids)


def purge_closed_cases(now=None):
    """Delete closed cases whose closing lies beyond the retention horizon.

    Messages go with their case (ON DELETE CASCADE). Open and answered cases
    and cases a directory fact cites stay. Returns counts only.

    The horizon is calendar months in UTC, whatever the session time zone: a
    case goes once its UTC closing time plus the retention months is at or
    before ``now`` in UTC. PostgreSQL clamps to the month's last day, so a
    case closed on 29 February goes on 28 February a year later.
    """
    now = now or datetime.now(UTC)
    with _cursor() as cur:
        cur.execute(
            """
            SELECT id FROM contact_cases
            WHERE status = 'closed'
              AND (closed_at AT TIME ZONE 'UTC') + make_interval(months => %s)
                  <= (%s::timestamptz AT TIME ZONE 'UTC')
            ORDER BY id
            FOR UPDATE SKIP LOCKED
            """,
            (CLOSED_CASE_RETENTION_MONTHS, now),
        )
        expired = [row["id"] for row in cur.fetchall()]
        cited = cited_case_ids(cur, expired) & set(expired)
        doomed = [case_id for case_id in expired if case_id not in cited]
        deleted = 0
        if doomed:
            cur.execute(
                "DELETE FROM contact_cases WHERE id = ANY(%s) AND status = 'closed'",
                (doomed,),
            )
            deleted = cur.rowcount
    return {"cases_deleted": deleted, "cited_cases_kept": len(cited)}
