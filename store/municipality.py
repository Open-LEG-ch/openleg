# SPDX-License-Identifier: AGPL-3.0-or-later
"""Municipality lookup repository.

Repository module for municipality lookup by id, bfs_number, subdomain, or
admin email. The connection seam is resolved via ``database.get_connection`` at
call time so existing tests that ``monkeypatch.setattr(database, "get_connection", ...)``
keep working unchanged and ``database`` can re-export these functions for
legacy callers.
"""

import logging

from email_validator import EmailNotValidError, validate_email

logger = logging.getLogger(__name__)

_APPROVED_CLAIM_JOIN = """
    FROM municipalities AS m
    LEFT JOIN municipality_claims AS c ON c.municipality_id = m.id
        AND c.status = 'approved'
"""


def _get_connection():
    import database

    return database.get_connection()


def get_municipality(
    bfs_number=None, subdomain=None, municipality_id=None, *, strict=False
):
    """Get a municipality by BFS number, subdomain, or database id."""
    try:
        with _get_connection() as conn, conn.cursor() as cur:
            if municipality_id:
                key, value = "id", municipality_id
            elif bfs_number:
                key, value = "bfs_number", bfs_number
            elif subdomain:
                key, value = "subdomain", subdomain
            else:
                return None
            cur.execute(
                f"SELECT m.*, c.id AS approved_claim_id {_APPROVED_CLAIM_JOIN} WHERE m.{key} = %s",
                (value,),
            )
            row = cur.fetchone()
            return dict(row) if row else None
    except Exception as e:
        if strict:
            raise
        logger.error(f"[DB] Error getting municipality: {e}")
        return None


def municipality_claim_delivery_address(email: str) -> str | None:
    try:
        address = validate_email(email.strip(), check_deliverability=False)
    except EmailNotValidError:
        return None
    return f"{address.local_part}@{address.ascii_domain}"


def municipality_claim_email_key(email: str) -> str | None:
    """Casefold the local part for approved lookup using the ASCII IDNA domain."""
    delivery_key = municipality_claim_delivery_address(email)
    return delivery_key.casefold() if delivery_key is not None else None


def has_pending_municipality_claim(cur, municipality_id, email):
    """Check the validated delivery address, with exact matching for invalid legacy values."""
    delivery_key = municipality_claim_delivery_address(email) or email
    cur.execute(
        """
        SELECT email FROM municipality_claims
        WHERE municipality_id = %s AND status = 'pending'
        """,
        (municipality_id,),
    )
    return any(
        (municipality_claim_delivery_address(row["email"]) or row["email"])
        == delivery_key
        for row in cur.fetchall()
    )


def get_approved_municipality_claims_by_email(
    email: str, *, municipality_id: int | None = None, strict: bool = False
) -> list[dict]:
    """Find approved claims for an address. Strict callers receive database errors."""
    key = municipality_claim_email_key(email)
    if key is None:
        return []
    municipality_filter = ""
    params = (key,)
    if municipality_id is not None:
        municipality_filter = "AND m.id = %s"
        params = (key, municipality_id)

    try:
        with _get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                f"""
                SELECT m.*, c.id AS approved_claim_id, c.email AS admin_email
                {_APPROVED_CLAIM_JOIN}
                WHERE c.email_key = %s {municipality_filter}
                ORDER BY m.id
                """,
                params,
            )
            return [dict(row) for row in cur.fetchall()]
    except Exception:
        if strict:
            raise
        logger.exception("[DB] Error getting approved municipality claims by email")
        return []


def get_municipality_by_admin_email(email: str) -> dict | None:
    """Return the first match for callers expecting a single municipality."""
    matches = get_approved_municipality_claims_by_email(email)
    return matches[0] if matches else None


def get_approved_municipality_claim(claim_id: int) -> dict | None:
    """Return the municipality and delivery address for one approved claim."""
    with _get_connection() as conn, conn.cursor() as cur:
        cur.execute(
            f"""
            SELECT m.id, m.admin_building_id, c.email
            {_APPROVED_CLAIM_JOIN}
            WHERE c.id = %s
            """,
            (claim_id,),
        )
        row = cur.fetchone()
        return dict(row) if row else None


def save_municipality(
    bfs_number,
    name,
    kanton="ZH",
    dso_name=None,
    population=None,
    subdomain=None,
):
    """Insert or update public municipality metadata."""
    try:
        with _get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO municipalities (bfs_number, name, kanton, dso_name, population, subdomain)
                    VALUES (%s, %s, %s, %s, %s, %s)
                    ON CONFLICT (bfs_number) DO UPDATE SET
                        name = EXCLUDED.name, dso_name = EXCLUDED.dso_name,
                        population = EXCLUDED.population, updated_at = CURRENT_TIMESTAMP
                    RETURNING id
                """,
                    (bfs_number, name, kanton, dso_name, population, subdomain),
                )
                row = cur.fetchone()
                return row["id"] if row else None
    except Exception as e:
        logger.error(f"[DB] Error saving municipality: {e}")
        return None


def get_all_municipalities(kanton=None):
    try:
        with _get_connection() as conn, conn.cursor() as cur:
            if kanton:
                cur.execute(
                    "SELECT * FROM municipalities WHERE kanton = %s ORDER BY name",
                    (kanton,),
                )
            else:
                cur.execute("SELECT * FROM municipalities ORDER BY name")
            return [dict(row) for row in cur.fetchall()]
    except Exception as e:
        logger.error(f"[DB] Error getting municipalities: {e}")
        return []


def update_municipality_status(bfs_number, status):
    try:
        with _get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                """
                UPDATE municipalities SET onboarding_status = %s, updated_at = CURRENT_TIMESTAMP
                WHERE bfs_number = %s
                """,
                (status, bfs_number),
            )
            return cur.rowcount > 0
    except Exception as e:
        logger.error(f"[DB] Error updating municipality status: {e}")
        return False


def submit_municipality_claim(
    bfs_number,
    name,
    email,
    *,
    kanton="ZH",
    population=None,
    subdomain=None,
    dso_name=None,
):
    """Return the new pending claim ID when the municipality still has no owner."""
    email_key = municipality_claim_email_key(email)
    if email_key is None:
        return None
    with _get_connection() as conn, conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO municipalities (bfs_number, name, kanton, dso_name, population, subdomain)
            VALUES (%s, %s, %s, %s, %s, %s)
            ON CONFLICT (bfs_number) DO NOTHING
            """,
            (bfs_number, name, kanton, dso_name, population, subdomain),
        )
        # Claim submission and review serialize on the same municipality row.
        cur.execute(
            "SELECT id FROM municipalities WHERE bfs_number = %s FOR NO KEY UPDATE",
            (bfs_number,),
        )
        municipality_id = cur.fetchone()["id"]
        if has_pending_municipality_claim(cur, municipality_id, email):
            return None
        cur.execute(
            """
            INSERT INTO municipality_claims (municipality_id, email, email_key)
            SELECT %s, %s, %s
            WHERE NOT EXISTS (
                SELECT 1 FROM municipality_claims
                WHERE municipality_id = %s AND status = 'approved'
            )
            RETURNING id
            """,
            (municipality_id, email, email_key, municipality_id),
        )
        row = cur.fetchone()
        return row["id"] if row else None


def list_municipality_claims_for_review():
    with _get_connection() as conn, conn.cursor() as cur:
        cur.execute("""
            SELECT c.id, c.email, c.created_at, c.status, m.name, m.bfs_number,
                   c.email_key IS NOT NULL AS has_valid_email,
                   c.email_key IS NOT NULL AND approved.id IS NULL AS can_approve
            FROM municipality_claims AS c
            JOIN municipalities AS m ON m.id = c.municipality_id
            LEFT JOIN municipality_claims AS approved ON approved.municipality_id = m.id
                AND approved.status = 'approved'
            WHERE c.status IN ('pending', 'approved')
            ORDER BY c.status = 'approved', m.name, m.bfs_number, c.created_at, c.id
        """)
        return [dict(row) for row in cur.fetchall()]


def review_municipality_claim(claim_id, *, approve, reviewed_by):
    """Review one pending claim and return the municipality and contact for mail."""
    status = "approved" if approve else "rejected"
    with _get_connection() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT m.id
            FROM municipalities AS m
            JOIN municipality_claims AS c ON c.municipality_id = m.id
            WHERE c.id = %s
            FOR NO KEY UPDATE OF m
            """,
            (claim_id,),
        )
        if not cur.fetchone():
            return None
        cur.execute(
            """
            UPDATE municipality_claims AS c
            SET status = %s, reviewed_by = %s, reviewed_at = CURRENT_TIMESTAMP
            FROM municipalities AS m
            WHERE c.id = %s AND c.status = 'pending' AND c.municipality_id = m.id
                AND (NOT %s OR (
                    c.email_key IS NOT NULL AND NOT EXISTS (
                        SELECT 1 FROM municipality_claims AS approved
                        WHERE approved.municipality_id = m.id AND approved.status = 'approved'
                    )
                ))
            RETURNING m.id, m.admin_building_id, c.email
            """,
            (status, reviewed_by, claim_id, approve),
        )
        row = cur.fetchone()
        if approve and row:
            cur.execute(
                """
                UPDATE municipalities SET onboarding_status = 'registered', updated_at = CURRENT_TIMESTAMP
                WHERE id = %s AND onboarding_status = 'pending'
                """,
                (row["id"],),
            )
        return dict(row) if row else None
