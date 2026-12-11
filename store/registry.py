# SPDX-License-Identifier: AGPL-3.0-or-later
"""Open LEG registry repository.

Repository module for the LEG registry domain: the ``leg_registry`` table
holds self-submitted, human-moderated listings of Swiss Lokale
Elektrizitätsgemeinschaften, independent of which platform (if any) formed
them. See ``docs/leg-registry.md`` for the product contract, in particular
the honesty boundary: a published entry is a moderated self-report, never a
verified grid-topology eligibility signal. The connection seam is resolved
via ``database.get_connection`` at call time so existing tests that
``monkeypatch.setattr(database, "get_connection", ...)`` keep working
unchanged and ``database`` can re-export these functions for legacy callers.
"""

import logging
from typing import Literal

import action_token
from locale_policy import require_recipient_locale
from store.unavailable import PublicDataUnavailable

logger = logging.getLogger(__name__)


class PublicRegistryUnavailable(RuntimeError):
    """The published directory cannot currently be read."""


def read_public_registry(*, filters=None, slug=None, page=1):
    """Read one bounded page; never select private registry columns.

    Unlike the historical administrative readers, a storage failure is distinct
    from an empty directory. Public visibility is fixed here, not caller input.
    """
    filters = filters or {}
    allowed = {"kanton", "plz", "leg_status", "q", "bfs_number"}
    if set(filters) - allowed or not isinstance(page, int) or not 1 <= page <= 10000:
        raise ValueError("Invalid directory search")
    clauses = ["moderation_status='published'"]
    params = []
    for field in ("kanton", "plz", "leg_status", "bfs_number"):
        if filters.get(field):
            clauses.append(field + "=%s")
            params.append(filters[field])
    if filters.get("q"):
        query = (
            str(filters["q"])
            .replace("\\", "\\\\")
            .replace("%", "\\%")
            .replace("_", "\\_")
        )
        clauses.append("(name ILIKE %s OR ort ILIKE %s)")
        params.extend(["%" + query + "%"] * 2)
    if slug is not None:
        clauses.append("slug=%s")
        params.append(slug)
    params.extend([26, (page - 1) * 25])
    try:
        with _get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                """SELECT slug,name,kanton,plz,ort,bfs_number,vnb_name,leg_status,
                member_count_estimate,description,website_url,source,claimed_at,
                last_verified_at,created_at,updated_at
                FROM leg_registry WHERE """
                + " AND ".join(clauses)
                + " ORDER BY created_at DESC,id DESC LIMIT %s OFFSET %s",
                tuple(params),
            )
            rows = [dict(row) for row in cur.fetchall()]
    except Exception as exc:
        raise PublicRegistryUnavailable("Published directory unavailable") from exc
    return {"entries": rows[:25], "has_next": len(rows) > 25 and page < 10000}


def _get_connection():
    import database

    return database.get_connection()


# === Registry Entry Operations ===


def save_registry_entry(
    slug: str,
    name: str,
    contact_email: str,
    kanton: str = "",
    plz: str = "",
    ort: str = "",
    bfs_number: int | None = None,
    vnb_name: str = "",
    member_count_estimate: int | None = None,
    leg_status: str = "planung",
    description: str = "",
    website_url: str = "",
    source: str = "self_submitted",
    preferred_locale: str = "de_CH",
) -> dict | None:
    """Create a new registry entry, pending moderation.

    Returns the newly created row as a dict (e.g. {"id": ...}), or None on
    failure.
    """
    preferred_locale = require_recipient_locale(preferred_locale)
    try:
        with _get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                """
                    INSERT INTO leg_registry (
                        slug, name, contact_email, kanton, plz, ort,
                        bfs_number, vnb_name, member_count_estimate,
                        leg_status, description, website_url,
                        moderation_status, source, preferred_locale
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                        %s, %s, %s
                    )
                    RETURNING id
                """,
                (
                    slug,
                    name,
                    contact_email,
                    kanton,
                    plz,
                    ort,
                    bfs_number,
                    vnb_name,
                    member_count_estimate,
                    leg_status,
                    description,
                    website_url,
                    "pending",
                    source,
                    preferred_locale,
                ),
            )
            row = cur.fetchone()
            return dict(row) if row else None
    except Exception as e:
        logger.error(f"[DB] Error saving registry entry: {e}")
        return None


def get_registry_entry(entry_id: int) -> dict | None:
    """Get a registry entry by id, regardless of moderation status."""
    try:
        with _get_connection() as conn, conn.cursor() as cur:
            cur.execute("SELECT * FROM leg_registry WHERE id = %s", (entry_id,))
            row = cur.fetchone()
            return dict(row) if row else None
    except Exception as e:
        logger.error(f"[DB] Error getting registry entry: {e}")
        return None


def get_registry_entry_by_slug(slug: str, *, strict: bool = False) -> dict | None:
    """Get a registry entry by slug, regardless of moderation status.

    Callers that serve public pages must filter on moderation_status
    themselves; this helper does not apply that filter. Strict readers raise
    PublicDataUnavailable instead of returning None.
    """
    try:
        with _get_connection() as conn, conn.cursor() as cur:
            cur.execute("SELECT * FROM leg_registry WHERE slug = %s", (slug,))
            row = cur.fetchone()
            return dict(row) if row else None
    except Exception as e:
        logger.error(f"[DB] Error getting registry entry by slug: {e}")
        if strict:
            raise PublicDataUnavailable from e
        return None


def list_registry_entries(
    kanton: str | None = None,
    plz: str | None = None,
    leg_status: str | None = None,
    q: str | None = None,
    moderation_status: str = "published",
    limit: int = 250,
    bfs_number: int | None = None,
    *,
    strict: bool = False,
) -> list[dict]:
    """List registry entries, defaulting to published-only.

    Every caller that serves a public page must rely on this default (or
    pass moderation_status='published' explicitly) rather than trust a
    client-supplied moderation status. Strict readers raise
    PublicDataUnavailable instead of returning [].
    """
    try:
        with _get_connection() as conn, conn.cursor() as cur:
            clauses = ["moderation_status = %s"]
            params: list = [moderation_status]
            if bfs_number is not None:
                clauses.append("bfs_number = %s")
                params.append(bfs_number)
            if kanton:
                clauses.append("kanton = %s")
                params.append(kanton)
            if plz:
                clauses.append("plz = %s")
                params.append(plz)
            if leg_status:
                clauses.append("leg_status = %s")
                params.append(leg_status)
            if q:
                clauses.append("(name ILIKE %s OR ort ILIKE %s)")
                params.extend([f"%{q}%", f"%{q}%"])
            where = " AND ".join(clauses)
            bounded_limit = max(1, min(int(limit), 500))
            params.append(bounded_limit)
            cur.execute(
                f"""
                    SELECT * FROM leg_registry
                    WHERE {where}
                    ORDER BY created_at DESC
                    LIMIT %s
                """,
                tuple(params),
            )
            return [dict(row) for row in cur.fetchall()]
    except Exception as e:
        logger.error(f"[DB] Error listing registry entries: {e}")
        if strict:
            raise PublicDataUnavailable from e
        return []


def list_registry_entries_needing_municipality() -> list[dict]:
    """List published entries whose municipality still needs a decision."""
    try:
        with _get_connection() as conn, conn.cursor() as cur:
            cur.execute("""
                SELECT * FROM leg_registry
                WHERE moderation_status = 'published' AND bfs_number IS NULL
                    AND NOT without_municipality
                ORDER BY created_at ASC, id ASC
                LIMIT 250
            """)
            return [dict(row) for row in cur.fetchall()]
    except Exception:
        logger.exception("[DB] Error listing registry entries needing a municipality")
        return []


def publish_registry_entry(
    entry_id: int, bfs_number: int | None, *, without_municipality: bool = False
) -> Literal["published", "stale", "invalid"]:
    """Apply the decision or classify the failure against the locked entry."""
    with _get_connection() as conn, conn.cursor() as cur:
        cur.execute(
            """
                WITH target AS (
                    SELECT id, bfs_number
                    FROM leg_registry
                    WHERE id = %s
                        AND (
                            moderation_status = 'pending'
                            OR (moderation_status = 'published' AND bfs_number IS NULL
                                AND NOT without_municipality)
                        )
                    FOR UPDATE
                ), decision AS (
                    SELECT %s::integer AS bfs_number, %s::boolean AS without_municipality
                ), publication AS (
                    UPDATE leg_registry AS entry
                    SET moderation_status = 'published',
                        bfs_number = CASE WHEN decision.without_municipality THEN NULL
                                          ELSE COALESCE(decision.bfs_number, target.bfs_number) END,
                        without_municipality = decision.without_municipality,
                        updated_at = CURRENT_TIMESTAMP
                    FROM target, decision
                    WHERE entry.id = target.id
                        AND CASE
                            WHEN decision.without_municipality THEN decision.bfs_number IS NULL
                            WHEN decision.bfs_number IS NULL THEN target.bfs_number IS NOT NULL
                            ELSE EXISTS (
                                SELECT 1 FROM municipality_profiles
                                WHERE bfs_number = decision.bfs_number
                            )
                        END
                    RETURNING entry.id
                )
                SELECT CASE
                    WHEN EXISTS (SELECT 1 FROM publication) THEN 'published'
                    WHEN EXISTS (SELECT 1 FROM target) THEN 'invalid'
                    ELSE 'stale'
                END AS outcome
            """,
            (entry_id, bfs_number, without_municipality),
        )
        return cur.fetchone()["outcome"]


def update_registry_entry_moderation(
    entry_id: int, moderation_status: str, moderation_note: str = ""
) -> bool:
    """Approve or reject a pending registry entry."""
    with _get_connection() as conn, conn.cursor() as cur:
        cur.execute(
            """
                UPDATE leg_registry
                SET moderation_status = %s, moderation_note = %s,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = %s AND moderation_status = 'pending'
            """,
            (moderation_status, moderation_note, entry_id),
        )
        return cur.rowcount > 0


def get_registry_pending_count() -> int:
    """Count entries awaiting moderation."""
    try:
        with _get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT COUNT(*) as count FROM leg_registry WHERE moderation_status = 'pending'"
                )
                row = cur.fetchone()
                return dict(row)["count"] if row else 0
    except Exception as e:
        logger.error(f"[DB] Error counting pending registry entries: {e}")
        return 0


def set_registry_claim_token(
    entry_id: int, token: str, ttl_seconds: int = 86400
) -> bool:
    """Set a claim-verification token for a registry entry."""
    try:
        with _get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                """
                    UPDATE leg_registry
                    SET claim_token = %s,
                        claim_token_expires_at = CURRENT_TIMESTAMP
                            + %s * INTERVAL '1 second',
                        updated_at = CURRENT_TIMESTAMP
                    WHERE id = %s
                """,
                (action_token.digest(token), ttl_seconds, entry_id),
            )
            return cur.rowcount > 0
    except Exception as e:
        logger.error(f"[DB] Error setting registry claim token: {e}")
        return False


def get_registry_entry_by_claim_token(token: str) -> dict | None:
    """Get a registry entry by claim token (only if not expired)."""
    try:
        with _get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT * FROM leg_registry
                    WHERE claim_token = %s AND claim_token_expires_at > CURRENT_TIMESTAMP
                """,
                    (action_token.digest(token),),
                )
                row = cur.fetchone()
                return dict(row) if row else None
    except Exception as e:
        logger.error(f"[DB] Error getting registry entry by claim token: {e}")
        return None


def set_registry_verification_token(
    entry_id: int, token: str, ttl_seconds: int = 86400
) -> bool:
    """Set a re-confirmation verification token for a registry entry."""
    try:
        with _get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                """
                    UPDATE leg_registry
                    SET verification_token = %s,
                        verification_token_expires_at = CURRENT_TIMESTAMP
                            + %s * INTERVAL '1 second',
                        updated_at = CURRENT_TIMESTAMP
                    WHERE id = %s
                """,
                (action_token.digest(token), ttl_seconds, entry_id),
            )
            return cur.rowcount > 0
    except Exception as e:
        logger.error(f"[DB] Error setting registry verification token: {e}")
        return False


def get_registry_entry_by_verification_token(token: str) -> dict | None:
    """Get a registry entry by verification token (only if not expired)."""
    try:
        with _get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                """
                    SELECT * FROM leg_registry
                    WHERE verification_token = %s
                        AND verification_token_expires_at > CURRENT_TIMESTAMP
                """,
                (action_token.digest(token),),
            )
            row = cur.fetchone()
            return dict(row) if row else None
    except Exception as e:
        logger.error(f"[DB] Error getting registry entry by verification token: {e}")
        return None


def mark_registry_entry_verified(entry_id: int) -> bool:
    """Record a re-confirmation: update last_verified_at, clear the token."""
    try:
        with _get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                """
                    UPDATE leg_registry
                    SET last_verified_at = CURRENT_TIMESTAMP,
                        verification_token = NULL,
                        verification_token_expires_at = NULL,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE id = %s
                """,
                (entry_id,),
            )
            return cur.rowcount > 0
    except Exception as e:
        logger.error(f"[DB] Error marking registry entry verified: {e}")
        return False


def get_registry_entries_needing_verification(
    stale_days: int = 90, limit: int = 50
) -> list[dict]:
    """Published entries never verified, or not verified in stale_days.

    Excludes entries that already have a live (unexpired) verification
    token so a nudge isn't re-sent while one is pending.
    """
    try:
        with _get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                """
                    SELECT * FROM leg_registry
                    WHERE moderation_status = 'published'
                        AND (
                            last_verified_at IS NULL
                            OR last_verified_at < CURRENT_TIMESTAMP
                                - %s * INTERVAL '1 day'
                        )
                        AND (
                            verification_token IS NULL
                            OR verification_token_expires_at <= CURRENT_TIMESTAMP
                        )
                    ORDER BY last_verified_at ASC NULLS FIRST
                    LIMIT %s
                """,
                (stale_days, limit),
            )
            return [dict(row) for row in cur.fetchall()]
    except Exception as e:
        logger.error(f"[DB] Error listing registry entries needing verification: {e}")
        return []


def mark_registry_entry_claimed(entry_id: int, claimed_by_email: str) -> bool:
    """Mark a registry entry as claimed and clear its claim token."""
    try:
        with _get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                """
                    UPDATE leg_registry
                    SET source = 'claimed', claimed_at = CURRENT_TIMESTAMP,
                        claimed_by_email = %s, claim_token = NULL,
                        claim_token_expires_at = NULL, updated_at = CURRENT_TIMESTAMP
                    WHERE id = %s
                """,
                (claimed_by_email, entry_id),
            )
            return cur.rowcount > 0
    except Exception as e:
        logger.error(f"[DB] Error marking registry entry claimed: {e}")
        return False
