# SPDX-License-Identifier: AGPL-3.0-or-later
"""Interest intake, verification, retention and municipality aggregates."""

import json
import logging

import action_token
from locale_policy import require_recipient_locale

logger = logging.getLogger(__name__)

UNVERIFIED_INTEREST_RETENTION_DAYS = 365
VERIFIED_COVERAGE_RETENTION_MONTHS = 12


class InterestReadUnavailable(RuntimeError):
    """An interest query failed, independently of an empty result."""


def _get_connection():
    import database

    return database.get_connection()


def save_coverage_request(
    *,
    request_id,
    email,
    address,
    plz,
    municipality_name,
    canton,
    bfs_number,
    roles,
    has_solar,
    verification_token=None,
    preferred_locale="de_CH",
    on_saved=None,
):
    """Persist an address-coverage request pending email verification."""
    canonical_locale = require_recipient_locale(preferred_locale)
    try:
        with _get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO coverage_requests (
                    request_id, email, address, plz, municipality_name, canton,
                    bfs_number, roles, has_solar, verification_token,
                    token_expires_at, preferred_locale
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                    CURRENT_TIMESTAMP + INTERVAL '30 days', %s)
                """,
                (
                    request_id,
                    email,
                    address,
                    plz,
                    municipality_name,
                    canton,
                    bfs_number,
                    json.dumps(roles),
                    has_solar,
                    action_token.digest(verification_token)
                    if verification_token
                    else None,
                    canonical_locale,
                ),
            )
            if on_saved is not None:
                on_saved(cur)
            return True
    except Exception:
        logger.exception("[DB] Error saving coverage request")
        return False


def verify_coverage_request(token):
    """Verify one current coverage request without returning personal data."""
    try:
        with _get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                """
                UPDATE coverage_requests
                SET verified = TRUE,
                    verified_at = CURRENT_TIMESTAMP,
                    verification_token = NULL,
                    updated_at = CURRENT_TIMESTAMP
                WHERE verification_token = %s
                  AND verified = FALSE
                  AND token_expires_at > CURRENT_TIMESTAMP
                RETURNING email, bfs_number, municipality_name
                """,
                (action_token.digest(token),),
            )
            row = cur.fetchone()
            return dict(row) if row else None
    except Exception:
        logger.exception("[DB] Error verifying coverage request")
        return None


def cleanup_expired_interest():
    """Delete stale unverified and year-old unresolved interest records."""
    try:
        with _get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                f"""
                DELETE FROM coverage_requests
                WHERE (verified = FALSE AND created_at < CURRENT_TIMESTAMP - INTERVAL '{UNVERIFIED_INTEREST_RETENTION_DAYS} days')
                   OR (verified = TRUE AND verified_at < CURRENT_TIMESTAMP - INTERVAL '{VERIFIED_COVERAGE_RETENTION_MONTHS} months')
                """
            )
            coverage_deleted = cur.rowcount
            cur.execute(
                f"""
                DELETE FROM buildings
                WHERE verified = FALSE
                  AND COALESCE(verification_requested_at, registered_at)
                      < CURRENT_TIMESTAMP - INTERVAL '{UNVERIFIED_INTEREST_RETENTION_DAYS} days'
                  AND NOT EXISTS (SELECT 1 FROM communities WHERE communities.admin_building_id = buildings.building_id)
                """
            )
            return {
                "coverage_requests_deleted": coverage_deleted,
                "buildings_deleted": cur.rowcount,
            }
    except Exception:
        logger.exception("[DB] Error cleaning expired interest")
        return None


def get_operator_interest_records(limit=500):
    """Return both intake paths for the private operator dashboard."""
    try:
        limit = max(1, min(int(limit), 2000))
    except (TypeError, ValueError):
        limit = 500
    try:
        with _get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                """
                SELECT 'address_check' AS source, email, address, plz,
                       municipality_name, canton, bfs_number, roles, has_solar,
                       verified, registered_at AS created_at
                FROM buildings
                UNION ALL
                SELECT 'coverage_request' AS source, email, address, plz,
                       municipality_name, canton, bfs_number, roles, has_solar,
                       verified, created_at
                FROM coverage_requests
                ORDER BY created_at DESC
                LIMIT %s
                """,
                (limit,),
            )
            return [dict(row) for row in cur.fetchall()]
    except Exception:
        logger.exception("[DB] Error loading operator interest records")
        return []


def get_operator_interest_counts():
    """Count both raw intake sources independently of the displayed row limit."""
    try:
        with _get_connection() as conn, conn.cursor() as cur:
            cur.execute("""
                SELECT COUNT(*) FILTER (WHERE verified IS TRUE) AS interest_verified,
                       COUNT(*) FILTER (WHERE verified IS NOT TRUE) AS interest_unverified
                FROM (
                    SELECT verified FROM buildings
                    UNION ALL
                    SELECT verified FROM coverage_requests
                ) interest
            """)
            row = cur.fetchone()
            return {
                "interest_verified": int(row["interest_verified"]),
                "interest_unverified": int(row["interest_unverified"]),
            }
    except Exception:
        logger.exception("[DB] Error counting operator interest records")
        return {"interest_verified": None, "interest_unverified": None}


def get_interest_counts_by_bfs(*, strict=False):
    """Return exact household totals; strict readers raise on query failure."""
    try:
        with _get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                """
                SELECT bfs_number, COUNT(*) AS interest_count
                FROM verified_interest
                GROUP BY bfs_number
                """
            )
            return {
                int(row["bfs_number"]): int(row["interest_count"])
                for row in cur.fetchall()
            }
    except Exception:
        logger.exception("[DB] Error loading municipality interest counts")
        if strict:
            raise InterestReadUnavailable from None
        return {}


def get_interest_count(bfs_number, *, strict=False):
    """Return a municipality total, or None for an absent/failed lookup.

    Strict readers raise on query failure; an absent municipality stays None.
    The default keeps the notification's existing one-person fallback.
    """
    try:
        with _get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                """
                SELECT COUNT(*) AS interest_count FROM verified_interest
                WHERE bfs_number = %s GROUP BY bfs_number
                """,
                (bfs_number,),
            )
            row = cur.fetchone()
            return int(row["interest_count"]) if row else None
    except Exception:
        logger.exception("[DB] Error loading municipality interest count")
        if strict:
            raise InterestReadUnavailable from None
        return None


def get_verified_interest_recipients(bfs_number, exclude_email=""):
    """Return distinct verified recipient addresses for one municipality."""
    return [
        row["email"]
        for row in get_verified_interest_recipient_preferences(
            bfs_number, exclude_email
        )
    ]


def get_verified_interest_recipient_preferences(bfs_number, exclude_email=""):
    """Read each canonical, consented recipient and its saved language together."""
    try:
        with _get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                """
                SELECT v.email,
                       CASE WHEN v.address_problem THEN coverage.preferred_locale
                            ELSE building.preferred_locale END AS preferred_locale
                FROM verified_interest v
                LEFT JOIN buildings building
                    ON building.building_id = v.source_id
                    AND v.address_problem = FALSE
                LEFT JOIN coverage_requests coverage
                    ON coverage.request_id = v.source_id
                    AND v.address_problem = TRUE
                LEFT JOIN consents c
                    ON c.building_id = v.source_id
                    AND v.address_problem = FALSE
                WHERE v.bfs_number = %s
                  AND v.email <> LOWER(%s)
                  AND (v.address_problem = TRUE OR c.updates_opt_in IS TRUE)
                ORDER BY v.email
                """,
                (bfs_number, exclude_email),
            )
            return [dict(row) for row in cur.fetchall() if row.get("email")]
    except Exception:
        logger.exception("[DB] Error loading verified interest recipients")
        return []


def get_municipality_interest_summary(bfs_number, *, strict=False):
    """Return aggregate demand facts; strict readers raise on query failure."""
    try:
        with _get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                """
                SELECT
                    COUNT(*) AS verified_total,
                    COUNT(*) FILTER (
                        WHERE created_at >= CURRENT_TIMESTAMP - INTERVAL '30 days'
                    ) AS last_30_days,
                    COUNT(*) FILTER (WHERE has_solar = TRUE) AS has_solar,
                    COUNT(*) FILTER (WHERE address_problem = TRUE) AS address_problems
                FROM verified_interest WHERE bfs_number = %s
                """,
                (bfs_number,),
            )
            summary = dict(cur.fetchone() or {})
            cur.execute(
                """
                SELECT role, COUNT(*) AS count
                FROM verified_interest,
                     LATERAL jsonb_array_elements_text(roles) AS expanded(role)
                WHERE bfs_number = %s
                GROUP BY role ORDER BY role
                """,
                (bfs_number,),
            )
            summary["roles"] = {
                row["role"]: int(row["count"]) for row in cur.fetchall()
            }
            return summary
    except Exception:
        logger.exception("[DB] Error loading municipality interest summary")
        if strict:
            raise InterestReadUnavailable from None
        return {}


def issue_coverage_verification(request_id, email, *, reserve_mail):
    """Issue a link for a pending coverage request that still owns this mailbox."""
    import secrets

    with _get_connection() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT preferred_locale FROM coverage_requests
            WHERE request_id = %s AND email = %s AND NOT verified
            FOR UPDATE
            """,
            (request_id, email),
        )
        row = cur.fetchone()
        if row is None or not reserve_mail(email, cursor=cur):
            return None
        token = secrets.token_urlsafe(32)
        cur.execute(
            """
            UPDATE coverage_requests
            SET verification_token = %s, token_expires_at = CURRENT_TIMESTAMP + INTERVAL '30 days'
            WHERE request_id = %s
            """,
            (action_token.digest(token), request_id),
        )
        return token, row["preferred_locale"]
