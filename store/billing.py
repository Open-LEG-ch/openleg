# SPDX-License-Identifier: AGPL-3.0-or-later
"""LEG community billing repository.

Repository module for the LEG community billing domain: billing periods,
billing line items, and communities. The connection seam is resolved via
``database.get_connection`` at call time so existing tests that
``monkeypatch.setattr(database, "get_connection", ...)`` keep working
unchanged and ``database`` can re-export these functions for legacy callers.
"""

from __future__ import annotations

import json
import logging
from collections import Counter, deque
from collections.abc import Set as AbstractSet
from datetime import date, datetime
from decimal import Decimal
from typing import cast

from psycopg2.errors import LockNotAvailable
from psycopg2.extras import Json

import billing_lifecycle
import billing_policy
import operator_actor
import payment_reconciliation
from billing_types import BillingCursor, InvoiceSnapshot, LineItem, Period
from operator_errors import IdempotencyConflict
from store import invoice_query as invoice_query_store
from store import operator_operations
from store.calculated_values import CALCULATED_VALUES_TERRITORY_JOIN
from store.invoice_identity import (
    REGISTRATION_MATCH_SQL,
    InvoiceRegistrationMismatch,
    lock_original_registrations,
)
from store.metering import LATEST_PERIOD_READINGS_SQL, VERACITY_FLAG_READING_MATCH_SQL
from store.operator_api import enqueue_event
from translation_markers import gettext_noop as _N

logger = logging.getLogger(__name__)


class BillingStoreError(RuntimeError):
    """Billing data could not be loaded from persistent storage."""


class BillingPolicyConflict(BillingStoreError):
    """A billing policy version already exists for this effective date."""


class BillingApprovalIdentitiesBusy(BillingStoreError):
    """The approval identities are locked by a concurrent change."""


def _is_unique_violation(error) -> bool:
    return getattr(error, "pgcode", None) == "23505"


def _get_connection():
    import database

    return database.get_connection()


def _json_default(value):
    """Serialize decimals and temporals in policy snapshots."""
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return str(value)


_DRAFT_SOURCE_INELIGIBLE_SQL = f"""
    p.status = 'draft'
    AND p.calculated_values_fingerprint IS NOT NULL
    AND NOT EXISTS (
        SELECT 1 FROM vnb_calculated_values_deliveries d
        {CALCULATED_VALUES_TERRITORY_JOIN}
        WHERE d.community_id = p.community_id
          AND d.content_fingerprint = p.calculated_values_fingerprint
          AND d.period_start = p.period_start AND d.period_end = p.period_end
          AND d.status = 'accepted'
          AND NOT EXISTS (
              SELECT 1 FROM vnb_calculated_values_events e WHERE e.delivery_id = d.id
          )
    )
"""


# === Billing Operations ===


def save_billing_period(
    community_id: str, period_start, period_end, summary: dict, prepared_by=None
) -> int:
    """Save billing period and line items from billing engine output.

    The preparer stays unset for automated runs: a community that requires
    dual control needs a confirmed human to submit the draft through
    ``record_billing_period_preparer`` before approval.
    """
    try:
        with _get_connection() as conn:
            with conn.cursor() as cur:
                reconciliation = summary.get("reconciliation")
                if not isinstance(reconciliation, dict):
                    raise InvoiceRegistrationMismatch(
                        "Die ursprünglichen Teilnehmerregistrierungen sind nicht belegt."
                    )
                lock_original_registrations(
                    cur,
                    reconciliation.get("participant_registrations"),
                    (
                        {item["participant_id"] for item in summary["line_items"]}
                        if summary.get("line_items")
                        else {item["id"] for item in summary.get("participants", [])}
                    ),
                )
                status = "draft"
                if summary.get("calculated_values_fingerprint"):
                    # Retain the snapshot if its source became ineligible during
                    # preparation, while leaving the live window available.
                    cur.execute(
                        "SELECT community_id FROM communities WHERE community_id = %s FOR UPDATE",
                        (community_id,),
                    )
                    cur.execute(
                        f"""SELECT EXISTS (
                            SELECT 1 FROM vnb_calculated_values_deliveries d
                            {CALCULATED_VALUES_TERRITORY_JOIN}
                            WHERE d.community_id = %s AND d.content_fingerprint = %s
                              AND d.period_start = %s AND d.period_end = %s
                              AND d.status = 'accepted'
                              AND NOT EXISTS (
                                  SELECT 1 FROM vnb_calculated_values_events e
                                  WHERE e.delivery_id = d.id
                              )
                            FOR SHARE OF b
                        ) AS evidence_current""",
                        (
                            community_id,
                            summary["calculated_values_fingerprint"],
                            period_start,
                            period_end,
                        ),
                    )
                    if not cur.fetchone()["evidence_current"]:
                        status = "invalidated"
                    else:
                        # The community and administrator are locked. UPDATE locks
                        # the old draft in the same transaction as the replacement.
                        cur.execute(
                            f"""UPDATE billing_periods p SET status = 'invalidated',
                                   reconciliation = COALESCE(p.reconciliation, '{{}}'::jsonb)
                                       || jsonb_build_object('invalidation_reason', CASE WHEN EXISTS (
                                           SELECT 1 FROM vnb_calculated_values_deliveries d
                                           JOIN communities c ON c.community_id = d.community_id
                                           JOIN buildings b ON b.building_id = c.admin_building_id
                                           WHERE d.community_id = p.community_id
                                             AND d.content_fingerprint = p.calculated_values_fingerprint
                                             AND d.period_start = p.period_start AND d.period_end = p.period_end
                                             AND d.status = 'accepted' AND d.territory <> b.city_id
                                       ) THEN 'source_territory_changed' ELSE 'source_ineligible' END)
                               WHERE p.community_id = %s AND p.period_start = %s AND p.period_end = %s
                                 AND {_DRAFT_SOURCE_INELIGIBLE_SQL}""",
                            (community_id, period_start, period_end),
                        )
                cur.execute(
                    """
                    INSERT INTO billing_periods
                    (community_id, period_start, period_end, total_production_kwh, total_allocated_kwh,
                     total_surplus_kwh, total_network_discount_chf, distribution_model,
                     network_level, internal_price_chf_per_kwh, grid_fee_chf_per_kwh,
                     timezone, input_fingerprint, source_document_ids,
                     reconciliation, billing_policy_snapshot, prepared_by,
                     battery_snapshot, prepared_at, calculated_values_fingerprint, status)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                            %s, %s::jsonb, %s::jsonb, %s::jsonb, %s, %s::jsonb,
                            CASE WHEN %s THEN NOW() END, %s, %s)
                    RETURNING id
                """,
                    (
                        community_id,
                        period_start,
                        period_end,
                        summary["total_production_kwh"],
                        summary["total_allocated_kwh"],
                        summary.get("total_surplus_kwh", 0),
                        summary["total_network_discount_chf"],
                        summary.get("distribution_model", "proportional"),
                        summary.get("network_level", "same"),
                        summary.get("internal_price_chf_per_kwh"),
                        summary.get("grid_fee_chf_per_kwh"),
                        summary.get("timezone", "Europe/Zurich"),
                        summary.get("input_fingerprint"),
                        json.dumps(summary.get("source_document_ids", [])),
                        json.dumps(summary.get("reconciliation", {})),
                        (
                            json.dumps(
                                summary["billing_policy_snapshot"],
                                default=_json_default,
                            )
                            if summary.get("billing_policy_snapshot")
                            else None
                        ),
                        prepared_by,
                        (
                            json.dumps(
                                summary["battery_snapshot"],
                                default=_json_default,
                            )
                            if summary.get("battery_snapshot")
                            else None
                        ),
                        bool(prepared_by and prepared_by != "system"),
                        summary.get("calculated_values_fingerprint"),
                        status,
                    ),
                )
                period_id = cur.fetchone()["id"]

                line_items = summary.get("line_items", [])
                participants = {
                    participant["id"]: participant
                    for participant in summary.get("participants", [])
                }
                for item in line_items:
                    participant = (
                        participants.get(item["participant_id"], {})
                        if item["item_type"] == "consumer_charge"
                        else {}
                    )
                    cur.execute(
                        """
                        INSERT INTO billing_line_items
                        (billing_period_id, participant_id, item_type, quantity_kwh,
                         unit_price_chf_per_kwh, amount_chf, consumption_kwh,
                         allocated_kwh, self_supply_ratio, internal_cost_chf,
                         network_discount_chf)
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                        (
                            period_id,
                            item["participant_id"],
                            item["item_type"],
                            item["quantity_kwh"],
                            item["unit_price_chf_per_kwh"],
                            item["amount_chf"],
                            participant.get("consumption_kwh"),
                            participant.get("allocated_kwh"),
                            participant.get("self_supply_ratio"),
                            participant.get("internal_cost_chf"),
                            participant.get("network_discount_chf"),
                        ),
                    )

                if not line_items:
                    for p in summary.get("participants", []):
                        cur.execute(
                            """
                            INSERT INTO billing_line_items
                            (billing_period_id, participant_id, consumption_kwh, allocated_kwh,
                             self_supply_ratio, internal_cost_chf, network_discount_chf)
                            VALUES (%s, %s, %s, %s, %s, %s, %s)
                        """,
                            (
                                period_id,
                                p["id"],
                                p["consumption_kwh"],
                                p["allocated_kwh"],
                                p["self_supply_ratio"],
                                p["internal_cost_chf"],
                                p["network_discount_chf"],
                            ),
                        )

                return period_id
    except Exception:
        logger.error("[DB] Error saving billing period")
        raise


def record_billing_period_preparer(
    period_id: int, community_id: str, actor_building_id: str
) -> bool:
    """Stamp the confirmed human who submits a draft for approval.

    Only draft periods in the exact community can be stamped; the latest
    preparer wins so a re-prepared draft always names a current actor.
    """
    if not actor_building_id:
        return False
    try:
        with _get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                """
                    UPDATE billing_periods
                    SET prepared_by = %s, prepared_at = NOW()
                    WHERE id = %s AND community_id = %s AND status = 'draft'
                    RETURNING id
                """,
                (actor_building_id, period_id, community_id),
            )
            return cur.fetchone() is not None
    except Exception as e:
        logger.error(f"[DB] Error recording billing preparer: {e}")
        raise BillingStoreError("Could not record billing preparer") from e


def lock_billing_approver_membership(
    cursor: BillingCursor, community_id: str, approver_id: str
) -> dict[str, object] | None:
    """Lock approval rights without locking the approver's profile."""
    try:
        cursor.execute(
            """
            SELECT role, access_roles, status FROM community_members
            WHERE community_id = %s AND building_id = %s
            FOR SHARE NOWAIT
            """,
            (community_id, approver_id),
        )
    except LockNotAvailable as e:
        raise BillingApprovalIdentitiesBusy(
            "Billing approval membership is being updated"
        ) from e
    row = cursor.fetchone()
    return dict(row) if row else None


def get_billing_approval_memberships(
    community_id: str,
    approver_id: str,
    preparer_id: str,
    *,
    cursor: BillingCursor | None = None,
    lock: bool = False,
) -> dict[str, object] | None:
    """Read the approver and preparer, using dashboard email matching."""
    if cursor is None:
        try:
            with _get_connection() as conn, conn.cursor() as cur:
                return get_billing_approval_memberships(
                    community_id, approver_id, preparer_id, cursor=cur, lock=lock
                )
        except BillingApprovalIdentitiesBusy:
            raise
        except Exception as e:
            raise BillingStoreError(
                "Could not load billing approval memberships"
            ) from e
    # Role changes can hold the membership while their audit insert waits for
    # the community row already locked by approval.
    lock_clause = "FOR SHARE OF membership, building NOWAIT" if lock else ""
    try:
        cursor.execute(
            f"""
            WITH identities AS MATERIALIZED (
                SELECT membership.building_id, membership.role, membership.access_roles,
                       membership.status, building.email
                FROM community_members membership
                JOIN buildings building ON building.building_id = membership.building_id
                WHERE membership.community_id = %s
                  AND membership.building_id IN (%s, %s)
                ORDER BY membership.building_id
                {lock_clause}
            )
            SELECT preparer.role, preparer.access_roles, preparer.status,
                   jsonb_build_object(
                       'role', approver.role,
                       'access_roles', approver.access_roles,
                       'status', approver.status
                   ) AS approver_membership,
                   preparer.email AS preparer_email, approver.email AS approver_email,
                   LOWER(preparer.email) = LOWER(approver.email) AS same_sign_in_email
            FROM identities approver
            LEFT JOIN identities preparer ON preparer.building_id = %s
            WHERE approver.building_id = %s
            """,
            (community_id, approver_id, preparer_id, preparer_id, approver_id),
        )
    except LockNotAvailable as e:
        raise BillingApprovalIdentitiesBusy(
            "Billing approval identities are being updated"
        ) from e
    row = cursor.fetchone()
    return dict(row) if row else None


def get_active_communities() -> list[dict]:
    """Get all communities with status='active'."""
    try:
        with _get_connection() as conn, conn.cursor() as cur:
            cur.execute("SELECT * FROM communities WHERE status = 'active'")
            return [dict(row) for row in cur.fetchall()]
    except Exception as e:
        logger.error("[DB] Error getting active communities")
        raise BillingStoreError("Could not load active communities") from e


def get_community_for_building(building_id: str) -> dict | None:
    """Get community for a building via community_members join."""
    try:
        with _get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                """
                    SELECT c.* FROM communities c
                    JOIN community_members cm ON c.community_id = cm.community_id
                    WHERE cm.building_id = %s AND c.status = 'active'
                    LIMIT 1
                """,
                (building_id,),
            )
            row = cur.fetchone()
            return dict(row) if row else None
    except Exception as e:
        logger.error(f"[DB] Error getting community for building: {e}")
        return None


def list_billing_periods(limit: int = 100) -> list[dict]:
    """List persisted billing periods, newest period first."""
    bounded_limit = max(1, min(int(limit), 500))
    try:
        with _get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                """
                SELECT * FROM billing_periods
                ORDER BY period_start DESC, id DESC
                LIMIT %s
                """,
                (bounded_limit,),
            )
            return [dict(row) for row in cur.fetchall()]
    except Exception as e:
        logger.error(f"[DB] Error listing billing periods: {e}")
        raise BillingStoreError("Could not list billing periods") from e


def get_billing_period(
    period_id: int,
    community_id: str | None = None,
    *,
    include_line_items: bool = True,
) -> dict | None:
    """Get billing period with line items."""
    try:
        with _get_connection() as conn, conn.cursor() as cur:
            if community_id is None:
                cur.execute("SELECT * FROM billing_periods WHERE id = %s", (period_id,))
            else:
                cur.execute(
                    """
                    SELECT * FROM billing_periods
                    WHERE id = %s AND community_id = %s
                    """,
                    (period_id, community_id),
                )
            period = cur.fetchone()
            if not period:
                return None
            result = dict(period)
            if include_line_items:
                cur.execute(
                    "SELECT * FROM billing_line_items WHERE billing_period_id = %s",
                    (period_id,),
                )
                result["line_items"] = [dict(row) for row in cur.fetchall()]
            return result
    except Exception as e:
        logger.error(f"[DB] Error getting billing period: {e}")
        raise BillingStoreError("Could not load billing period") from e


def list_community_billing_periods(
    community_id: str, *, limit: int | None = None, before: int | None = None
) -> list[dict]:
    """List a page of one community's billing periods, newest period first."""
    try:
        with _get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                """
                SELECT p.id, p.period_start, p.status, p.prepared_by
                FROM billing_periods p
                WHERE p.community_id = %s
                  AND (%s IS NULL OR (p.period_start, p.id) < (
                      SELECT cursor_period.period_start, cursor_period.id
                      FROM billing_periods cursor_period
                      WHERE cursor_period.id = %s
                        AND cursor_period.community_id = p.community_id
                  ))
                ORDER BY p.period_start DESC, p.id DESC
                LIMIT %s
                """,
                (community_id, before, before, limit),
            )
            return [dict(row) for row in cur.fetchall()]
    except Exception as e:
        logger.error(f"[DB] Error listing community billing periods: {e}")
        raise BillingStoreError("Could not list community billing periods") from e


def list_billing_draft_items(
    community_id: str, period_id: int, *, limit: int, after: str | None = None
) -> list[dict]:
    """Load the persisted positions for a page of draft participants."""
    try:
        with _get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                """
                WITH selected_period AS (
                    SELECT id, reconciliation FROM billing_periods
                    WHERE id = %s AND community_id = %s
                      AND status IN ('draft', 'invalidated')
                ), participants AS (
                    SELECT DISTINCT item.participant_id
                    FROM billing_line_items item
                    JOIN selected_period p ON p.id = item.billing_period_id
                    WHERE (%s IS NULL OR item.participant_id > %s)
                    ORDER BY item.participant_id
                    LIMIT %s
                )
                SELECT item.*, b.address AS participant_address
                FROM billing_line_items item
                JOIN participants USING (participant_id)
                JOIN selected_period p ON p.id = item.billing_period_id
                LEFT JOIN buildings b ON b.building_id = item.participant_id
                  AND b.referral_code = (
                      p.reconciliation->'participant_registrations'->>item.participant_id
                  )
                ORDER BY item.participant_id, item.id
                """,
                (period_id, community_id, after, after, limit),
            )
            return [dict(row) for row in cur.fetchall()]
    except Exception as e:
        logger.error(f"[DB] Error listing billing draft positions: {e}")
        raise BillingStoreError("Could not load billing draft positions") from e


def get_community_billing_progress(
    community_id: str, period_ids: list[int], *, include_timestamps: bool = False
) -> dict[int, dict]:
    """Summarize issued invoices and the current state of active ones per period."""
    if not period_ids:
        return {}
    try:
        with _get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                """
                SELECT i.billing_period_id, max(i.issued_at) AS approved_at,
                       bool_and(COALESCE(state.new_state, 'issued') IN ('delivered', 'paid'))
                           FILTER (WHERE COALESCE(state.new_state, 'issued') NOT IN ('cancelled', 'corrected'))
                           AS all_delivered,
                       bool_and(COALESCE(state.new_state, 'issued') = 'paid')
                           FILTER (WHERE COALESCE(state.new_state, 'issued') NOT IN ('cancelled', 'corrected'))
                           AS all_paid,
                       bool_and(COALESCE(state.new_state, 'issued') IN ('cancelled', 'corrected'))
                           AS all_cancelled,
                       CASE WHEN bool_and(
                           history.delivered_at IS NOT NULL OR history.cancelled_before_delivery
                       ) THEN max(history.delivered_at) END AS closed_delivered_at,
                       max(history.delivered_at)
                           FILTER (WHERE COALESCE(state.new_state, 'issued') NOT IN ('cancelled', 'corrected'))
                           AS delivered_at,
                       max(history.cancelled_at) AS cancelled_at,
                       max(history.paid_at)
                           FILTER (WHERE COALESCE(state.new_state, 'issued') NOT IN ('cancelled', 'corrected'))
                           AS paid_at
                FROM invoices i
                JOIN billing_periods p ON p.id = i.billing_period_id
                  AND p.community_id = i.community_id
                LEFT JOIN LATERAL (
                    SELECT e.new_state
                    FROM invoice_lifecycle_events e
                    WHERE e.invoice_id = i.id AND e.community_id = i.community_id
                    ORDER BY e.id DESC LIMIT 1
                ) state ON TRUE
                LEFT JOIN LATERAL (
                    SELECT max(e.created_at) FILTER (WHERE e.new_state = 'delivered')
                               AS delivered_at,
                           max(e.created_at) FILTER (WHERE e.new_state = 'paid')
                               AS paid_at,
                           max(e.created_at) FILTER (WHERE e.new_state = 'cancelled')
                               AS cancelled_at,
                           count(*) FILTER (
                               WHERE e.new_state = 'cancelled' AND e.previous_state = 'issued'
                           ) > 0 AS cancelled_before_delivery
                    FROM invoice_lifecycle_events e
                    WHERE %s AND e.invoice_id = i.id AND e.community_id = i.community_id
                      AND e.new_state <> e.previous_state
                      AND e.new_state IN ('delivered', 'paid', 'cancelled')
                ) history ON TRUE
                WHERE i.community_id = %s AND i.billing_period_id = ANY(%s)
                  AND p.status = 'issued' AND i.status = 'issued'
                GROUP BY i.billing_period_id
                """,
                (include_timestamps, community_id, period_ids),
            )
            return {row["billing_period_id"]: dict(row) for row in cur.fetchall()}
    except Exception as e:
        logger.error(f"[DB] Error summarizing billing progress: {e}")
        raise BillingStoreError("Could not summarize billing progress") from e


def count_billing_period_veracity_flags(
    community_id: str, period_ids: list[int]
) -> dict[int, int]:
    """Count flagged windows that match selected period readings and recorded sources."""
    if not period_ids:
        return {}
    selected_readings = LATEST_PERIOD_READINGS_SQL.format(
        scope="mp.community_id = p.community_id",
        start="p.period_start",
        end="p.period_end",
    )
    try:
        with _get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                f"""
                SELECT p.id, (
                    SELECT count(*) FROM sdat_veracity_flags
                    WHERE p.source_document_ids ? sdat_veracity_flags.document_id
                      AND window_start < p.period_end
                      AND COALESCE(window_end, window_start) >= p.period_start
                      AND EXISTS (
                          SELECT 1 FROM ({selected_readings}) r
                          WHERE {VERACITY_FLAG_READING_MATCH_SQL}
                      )
                ) AS flag_count
                FROM billing_periods p
                WHERE p.community_id = %s AND p.id = ANY(%s)
                  AND jsonb_typeof(p.source_document_ids) = 'array'
                  AND p.source_document_ids <> '[]'::jsonb
                """,
                (community_id, period_ids),
            )
            return {row["id"]: row["flag_count"] for row in cur.fetchall()}
    except Exception as e:
        logger.error(f"[DB] Error counting billing veracity flags: {e}")
        return {}


def list_period_invoices(cur: BillingCursor, period_id: int) -> list[dict[str, object]]:
    cur.execute(
        """
        SELECT * FROM invoices
        WHERE billing_period_id = %s
        ORDER BY participant_id
        """,
        (period_id,),
    )
    return [dict(row) for row in cur.fetchall()]


def list_invoice_numbers(
    cur: BillingCursor, community_id: str, prefix: str, year: int
) -> list[str]:
    """Read existing invoice numbers for a community, prefix and year."""
    cur.execute(
        """
        SELECT invoice_number FROM invoices
        WHERE community_id = %s AND invoice_number LIKE %s
        """,
        (community_id, f"{prefix}-{year}-%"),
    )
    return [cast(str, row["invoice_number"]) for row in cur.fetchall()]


def lock_active_billing_community(
    cur: BillingCursor, community_id: str
) -> dict[str, object] | None:
    """Lock the active community row on the caller's transaction."""
    cur.execute(
        """
        SELECT community_id, name, require_dual_control FROM communities
        WHERE community_id = %s AND status = 'active'
        FOR UPDATE
        """,
        (community_id,),
    )
    community_row = cur.fetchone()
    return dict(community_row) if community_row else None


def lock_billing_period(
    cur: BillingCursor, period_id: int, community_id: str
) -> dict[str, object] | None:
    """Lock the period scoped to its community."""
    cur.execute(
        """
        SELECT * FROM billing_periods
        WHERE id = %s AND community_id = %s
        FOR UPDATE
        """,
        (period_id, community_id),
    )
    row = cur.fetchone()
    return dict(row) if row else None


def get_current_billing_source(
    cur: BillingCursor, community_id: str, period: Period
) -> dict[str, object] | None:
    """Read the accepted source for the exact draft window and fingerprint."""
    cur.execute(
        f"""SELECT d.* FROM vnb_calculated_values_deliveries d
           {CALCULATED_VALUES_TERRITORY_JOIN}
           WHERE d.community_id = %s AND d.content_fingerprint = %s
             AND d.period_start = %s AND d.period_end = %s
             AND d.status = 'accepted'
             AND NOT EXISTS (
                 SELECT 1 FROM vnb_calculated_values_events e
                 WHERE e.delivery_id = d.id
             )
           FOR SHARE OF b""",
        (
            community_id,
            period["calculated_values_fingerprint"],
            period["period_start"],
            period["period_end"],
        ),
    )
    source_row = cur.fetchone()
    return dict(source_row) if source_row else None


def list_billing_line_items(cur: BillingCursor, period_id: int) -> list[LineItem]:
    """Read the persisted line items in their original order."""
    cur.execute(
        """
        SELECT * FROM billing_line_items
        WHERE billing_period_id = %s
        ORDER BY id
        """,
        (period_id,),
    )
    return [cast(LineItem, dict(item)) for item in cur.fetchall()]


def lock_billing_registrations(
    cur: BillingCursor, participants: AbstractSet[str]
) -> dict[str, str]:
    """Lock registrations until the caller's approval transaction completes."""
    try:
        cur.execute(
            """SELECT building_id,referral_code FROM buildings
               WHERE building_id=ANY(%s) ORDER BY building_id FOR SHARE NOWAIT""",
            (sorted(participants),),
        )
    except LockNotAvailable as e:
        raise BillingApprovalIdentitiesBusy from e
    return _locked_registration_codes(cur)


def insert_approved_invoice(
    cur: BillingCursor,
    period_id: int,
    community_id: str,
    invoice_number: str,
    snapshot: InvoiceSnapshot,
    provenance_snapshot: dict[str, object],
) -> None:
    """Insert one frozen invoice on the caller's transaction."""
    cur.execute(
        """
            INSERT INTO invoices (
                billing_period_id, community_id, participant_id,
                invoice_number, total_chf, policy_snapshot,
                provenance_snapshot, line_items_snapshot,
                net_chf, vat_rate_pct, vat_chf, gross_chf,
                issue_date, due_date, status, issued_at
            ) VALUES (
                %s, %s, %s, %s, %s, %s::jsonb, %s::jsonb, %s::jsonb,
                %s, %s, %s, %s, %s, %s, 'issued', NOW()
            )
            """,
        (
            period_id,
            community_id,
            snapshot["participant_id"],
            invoice_number,
            snapshot["gross_chf"],
            json.dumps(snapshot["policy_snapshot"]),
            json.dumps(provenance_snapshot),
            json.dumps(snapshot["line_items_snapshot"]),
            snapshot["net_chf"],
            snapshot["vat_rate_pct"],
            snapshot["vat_chf"],
            snapshot["gross_chf"],
            snapshot["issue_date"],
            snapshot["due_date"],
        ),
    )


def mark_billing_period_issued(
    cur: BillingCursor, period_id: int, approver_id: str | None
) -> None:
    """Record issuance and the approval on the caller's transaction."""
    cur.execute(
        """
        UPDATE billing_periods
        SET status = 'issued', approved_by = %s, approved_at = statement_timestamp()
        WHERE id = %s
        """,
        (approver_id, period_id),
    )


def get_billing_period_for_window(
    community_id: str, period_start, period_end
) -> dict | None:
    """Return the immutable period occupying a community window, if any."""
    with _get_connection() as conn, conn.cursor() as cur:
        cur.execute(
            f"""
            SELECT id, input_fingerprint, status,
                   ({_DRAFT_SOURCE_INELIGIBLE_SQL}) AS source_ineligible
            FROM billing_periods p
            WHERE community_id = %s AND period_start = %s AND period_end = %s
              AND status IS DISTINCT FROM 'invalidated'
            """,
            (community_id, period_start, period_end),
        )
        row = cur.fetchone()
        return dict(row) if row else None


def get_billing_policy(community_id: str, period_start, period_end) -> dict | None:
    """Return the complete effective policy covering the billing period.

    Fails closed: the newest version with ``effective_from <= period_start`` is
    selected first. Coverage, completeness and interior-boundary checks are
    applied only to that exact row, so an expired or incomplete newest version
    can never fall back to an older complete version.
    """
    with _get_connection() as conn, conn.cursor() as cur:
        cur.execute(
            """
            WITH newest AS (
                SELECT t.id, t.community_id, t.internal_price_chf_per_kwh,
                       t.grid_fee_chf_per_kwh, t.settlement_fee_chf_per_kwh,
                       t.network_level,
                       t.distribution_model, t.vat_mode, t.vat_rate_pct,
                       t.payment_days, t.invoice_prefix, t.delivery_method,
                       t.effective_from, t.effective_to
                FROM billing_tariffs t
                JOIN communities c ON c.community_id = t.community_id
                WHERE t.community_id = %s
                  AND c.status = 'active'
                  AND t.effective_from <= %s
                ORDER BY t.effective_from DESC
                LIMIT 1
            )
            SELECT id AS tariff_id, t.community_id,
                   internal_price_chf_per_kwh, grid_fee_chf_per_kwh,
                   settlement_fee_chf_per_kwh,
                   network_level, distribution_model, vat_mode, vat_rate_pct,
                   payment_days, invoice_prefix, delivery_method,
                   effective_from
            FROM newest t
            WHERE (t.effective_to IS NULL OR t.effective_to >= %s)
              AND t.distribution_model IS NOT NULL
              AND t.vat_mode IS NOT NULL
              AND t.vat_rate_pct IS NOT NULL
              AND t.payment_days IS NOT NULL
              AND t.invoice_prefix IS NOT NULL
              AND t.delivery_method IS NOT NULL
              AND NOT EXISTS (
                  SELECT 1 FROM billing_tariffs newer
                  WHERE newer.community_id = t.community_id
                    AND newer.effective_from > %s
                    AND newer.effective_from < %s
              )
            """,
            (community_id, period_start, period_end, period_start, period_end),
        )
        row = cur.fetchone()
        return dict(row) if row else None


def save_billing_policy(community_id: str, policy: dict) -> int:
    """Insert one immutable billing policy version.

    Insert-only: a new effective version never mutates earlier versions. A
    duplicate (community_id, effective_from) is refused with
    BillingPolicyConflict; any other storage failure fails closed with
    BillingStoreError.
    """
    try:
        columns = ("community_id", *billing_policy.EDITABLE_POLICY_FIELDS)
        column_sql = ", ".join(columns)
        placeholders = ", ".join("%s" for _ in columns)
        values = (
            community_id,
            *(
                policy.get(field, 0)
                if field == "settlement_fee_chf_per_kwh"
                else policy[field]
                for field in columns[1:]
            ),
        )
        with _get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                f"""
                INSERT INTO billing_tariffs
                ({column_sql})
                VALUES ({placeholders})
                RETURNING id
                """,
                values,
            )
            return cur.fetchone()["id"]
    except Exception as e:
        if _is_unique_violation(e):
            raise BillingPolicyConflict(
                "A billing policy version already exists for this effective date"
            ) from e
        logger.error(f"[DB] Error saving billing policy: {e}")
        raise BillingStoreError("Could not save billing policy") from e


def get_invoices_for_participant(building_id: str) -> list[dict]:
    """List one member's own issued invoices, newest issue date first.

    Selects the frozen integrity fields needed to validate each summary before
    display. The route still returns only the display-ready summary fields.
    """
    try:
        with _get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                f"""
                SELECT i.id, i.community_id, i.participant_id, i.invoice_number,
                       i.policy_snapshot, i.provenance_snapshot,
                       i.line_items_snapshot, i.net_chf, i.vat_rate_pct, i.vat_chf,
                       i.gross_chf, i.issue_date, i.due_date,
                       COALESCE((
                           SELECT e.new_state FROM invoice_lifecycle_events e
                           WHERE e.invoice_id = i.id ORDER BY e.id DESC LIMIT 1
                       ), 'issued') AS lifecycle_state,
                       original.invoice_number AS corrects_invoice_number,
                       replacement.invoice_number AS corrected_by_invoice_number
                FROM invoices i
                JOIN buildings b ON b.building_id=i.participant_id
                LEFT JOIN invoice_corrections correction
                  ON correction.corrected_invoice_id = i.id
                LEFT JOIN invoices original
                  ON original.id = correction.original_invoice_id
                LEFT JOIN invoice_corrections reverse_correction
                  ON reverse_correction.original_invoice_id = i.id
                LEFT JOIN invoices replacement
                  ON replacement.id = reverse_correction.corrected_invoice_id
                WHERE i.participant_id = %s AND i.status = 'issued'
                  AND {REGISTRATION_MATCH_SQL}
                ORDER BY i.issue_date DESC, i.id DESC
                """,
                (building_id,),
            )
            return [dict(row) for row in cur.fetchall()]
    except Exception as e:
        logger.error(f"[DB] Error listing participant invoices: {e}")
        raise BillingStoreError("Could not list invoices") from e


def get_invoice_for_participant(invoice_id: int, building_id: str) -> dict | None:
    """Return one issued invoice only if it belongs to building_id.

    The participant_id filter is in the same query as the id lookup, so a
    missing invoice and another participant's invoice are indistinguishable.
    Issuer identity comes from the immutable provenance snapshot; this read
    never joins mutable community data.
    """
    try:
        with _get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                f"""
                SELECT i.*,
                       COALESCE((
                           SELECT e.new_state FROM invoice_lifecycle_events e
                           WHERE e.invoice_id = i.id ORDER BY e.id DESC LIMIT 1
                       ), 'issued') AS lifecycle_state,
                       original.invoice_number AS corrects_invoice_number,
                       replacement.invoice_number AS corrected_by_invoice_number
                FROM invoices i
                JOIN buildings b ON b.building_id=i.participant_id
                LEFT JOIN invoice_corrections correction
                  ON correction.corrected_invoice_id = i.id
                LEFT JOIN invoices original
                  ON original.id = correction.original_invoice_id
                LEFT JOIN invoice_corrections reverse_correction
                  ON reverse_correction.original_invoice_id = i.id
                LEFT JOIN invoices replacement
                  ON replacement.id = reverse_correction.corrected_invoice_id
                WHERE i.id = %s AND i.participant_id = %s AND i.status = 'issued'
                  AND {REGISTRATION_MATCH_SQL}
                """,
                (invoice_id, building_id),
            )
            row = cur.fetchone()
            return dict(row) if row else None
    except Exception as e:
        logger.error(f"[DB] Error getting participant invoice: {e}")
        raise BillingStoreError("Could not load invoice") from e


def _locked_invoice(cur, invoice_id, community_id, *, locking=True):
    """Read a scoped invoice and recipient, locking except for snapshot previews."""
    cur.execute(
        f"""
        SELECT i.*, b.building_id AS matched_building_id,
               b.email AS recipient_email, b.preferred_locale AS recipient_locale
        FROM invoices i
        LEFT JOIN buildings b ON b.building_id = i.participant_id
          AND {REGISTRATION_MATCH_SQL}
        WHERE i.id = %s AND i.community_id = %s AND i.status = 'issued'
        {"FOR UPDATE OF i" if locking else ""}
        """,
        (invoice_id, community_id),
    )
    row = cur.fetchone()
    if not row:
        raise billing_lifecycle.InvoiceLifecycleError(_N("Rechnung nicht gefunden."))
    return dict(row)


def _current_invoice_state(cur, invoice_id):
    cur.execute(
        """
        SELECT new_state FROM invoice_lifecycle_events
        WHERE invoice_id = %s ORDER BY id DESC LIMIT 1
        """,
        (invoice_id,),
    )
    row = cur.fetchone()
    return row["new_state"] if row else "issued"


def _append_invoice_event(
    cur,
    *,
    invoice_id,
    community_id,
    actor_id,
    event_type,
    previous_state,
    new_state,
    idempotency_key,
    reason=None,
    reference=None,
    effective_date=None,
    payment_match=None,
):
    cur.execute(
        """
        INSERT INTO invoice_lifecycle_events (
            invoice_id, community_id, actor_id, event_type,
            previous_state, new_state, reason, reference, effective_date,
            idempotency_key, actor, payment_match
        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (invoice_id, idempotency_key) DO NOTHING
        """,
        (
            invoice_id,
            community_id,
            actor_id,
            event_type,
            previous_state,
            new_state,
            reason,
            reference,
            effective_date,
            idempotency_key,
            Json(operator_actor.snapshot()),
            Json(payment_match) if payment_match is not None else None,
        ),
    )
    if cur.rowcount > 0:
        # One funnel for UI and API lifecycle writes: the signed operator
        # event carries only the resulting state, never snapshot content.
        enqueue_event(
            cur,
            f"invoice.{event_type}",
            str(invoice_id),
            community_id,
            {"status": new_state},
        )


def _policy_dict(value):
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            decoded = json.loads(value)
        except ValueError:
            decoded = None
        if isinstance(decoded, dict):
            return decoded
    raise billing_lifecycle.InvoiceLifecycleError(
        "Die Rechnung hat keine gültige Zustellrichtlinie."
    )


_INVOICE_LIFECYCLE_STATE = """
    COALESCE((
        SELECT e.new_state FROM invoice_lifecycle_events e
        WHERE e.invoice_id = i.id AND e.community_id = i.community_id
        ORDER BY e.id DESC LIMIT 1
    ), 'issued')
"""
_COMMUNITY_INVOICE_ROWS = f"""
SELECT i.id, i.community_id, i.participant_id, i.invoice_number,
       i.gross_chf, i.issue_date, i.due_date, i.policy_snapshot,
       b.address AS participant_address,
       COALESCE(i.provenance_snapshot->>'period_start',
                period.period_start::text) AS period_start,
       EXISTS (
           SELECT 1 FROM invoice_queries q
           WHERE q.invoice_id = i.id AND q.community_id = i.community_id
       ) AS has_question,
       (
           SELECT e.reference FROM invoice_lifecycle_events e
           WHERE e.invoice_id = i.id AND e.community_id = i.community_id
             AND e.event_type = 'paid'
           ORDER BY e.id DESC LIMIT 1
       ) AS payment_reference,
       i.provenance_snapshot->>'participant_registration_id'
           AS participant_registration_id,
       {_INVOICE_LIFECYCLE_STATE} AS lifecycle_state,
       correction.original_invoice_id AS corrects_invoice_id,
       original.invoice_number AS corrects_invoice_number,
       replacement.invoice_number AS corrected_by_invoice_number,
       delivery.status AS delivery_job_status
FROM invoices i
LEFT JOIN buildings b ON b.building_id = i.participant_id
  AND {REGISTRATION_MATCH_SQL}
LEFT JOIN billing_periods period ON period.id = i.billing_period_id
  AND period.community_id = i.community_id
LEFT JOIN invoice_delivery_jobs delivery ON delivery.invoice_id = i.id
  AND delivery.community_id = i.community_id
LEFT JOIN invoice_corrections correction
  ON correction.corrected_invoice_id = i.id
LEFT JOIN invoices original
  ON original.id = correction.original_invoice_id
LEFT JOIN invoice_corrections reverse_correction
  ON reverse_correction.original_invoice_id = i.id
LEFT JOIN invoices replacement
  ON replacement.id = reverse_correction.corrected_invoice_id
WHERE i.community_id = %s AND i.status = 'issued'
"""


def list_community_invoices(
    community_id: str, *, invoice_id: int | None = None
) -> list[dict]:
    """List issued invoices with their derived lifecycle and correction links."""
    invoice_filter = "" if invoice_id is None else "AND i.id = %s"
    params = (community_id,) if invoice_id is None else (community_id, invoice_id)
    return _read_community_invoice_rows(
        f"{_COMMUNITY_INVOICE_ROWS} {invoice_filter} ORDER BY i.issue_date DESC, i.id DESC",
        params,
    )


def page_community_invoices(
    community_id: str,
    *,
    states: tuple[str, ...] = (),
    with_question: bool = False,
    search: str = "",
    limit: int,
    offset: int,
) -> list[dict]:
    """Return a bounded slice of one LEG's invoices after applying its filters."""
    conditions = []
    params: list = [community_id]
    if states:
        conditions.append("lifecycle_state = ANY(%s)")
        params.append(list(states))
    if with_question:
        conditions.append("has_question")
    if search:
        # Fold sharp S and both Greek sigma forms after ICU lowercasing.
        literal = search.replace("!", "!!").replace("%", "!%").replace("_", "!_")
        pattern = f"%{literal}%"
        fold_sql = (
            """translate(replace(lower({} COLLATE "und-x-icu"), 'ß', 'ss'), 'ς', 'σ')"""
        )
        fields = ("invoice_number", "participant_address", "payment_reference")
        matches = [
            f"{fold_sql.format(field)} LIKE {fold_sql.format('%s')} ESCAPE '!'"
            for field in fields
        ]
        conditions.append("(" + " OR ".join(matches) + ")")
        params.extend([pattern] * len(fields))
    filters = "WHERE " + " AND ".join(conditions) if conditions else ""
    return _read_community_invoice_rows(
        f"""
        SELECT * FROM ({_COMMUNITY_INVOICE_ROWS}) AS scoped_invoices
        {filters}
        ORDER BY issue_date DESC, id DESC
        LIMIT %s OFFSET %s
        """,
        (*params, limit, offset),
    )


def has_community_invoices(community_id: str) -> bool:
    """Check for an issued invoice without loading rows or counting history."""
    try:
        with _get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                """
                SELECT EXISTS (
                    SELECT 1 FROM invoices WHERE community_id = %s AND status = 'issued'
                ) AS has_invoices
                """,
                (community_id,),
            )
            return cur.fetchone()["has_invoices"]
    except Exception as e:
        logger.error(f"[DB] Error checking for community invoices: {e}")
        raise BillingStoreError("Could not check for community invoices") from e


def list_community_invoice_payment_rows(
    community_id: str, invoice_ids: list[int]
) -> list[dict]:
    """Read the invoices referenced by this page of bank statement entries."""
    if not invoice_ids:
        return []
    return _read_community_invoice_rows(
        f"""
        SELECT i.id, i.invoice_number, i.gross_chf,
               {_INVOICE_LIFECYCLE_STATE} AS lifecycle_state
        FROM invoices i
        WHERE i.community_id = %s AND i.status = 'issued'
          AND i.id = ANY(%s)
        """,
        (community_id, invoice_ids),
    )


def page_open_payment_invoices(
    community_id: str,
    *,
    limit: int,
    before: int | None,
    overdue_before: date | None = None,
) -> list[dict]:
    """Read only delivered, unpaid invoices for the payments page."""
    return _read_community_invoice_rows(
        f"""
        SELECT i.id, i.invoice_number, i.gross_chf, i.due_date
        FROM invoices i
        WHERE i.community_id = %s AND i.status = 'issued'
          AND (%s IS NULL OR i.id < %s)
          AND (%s IS NULL OR i.due_date < %s)
          AND {_INVOICE_LIFECYCLE_STATE} = 'delivered'
        ORDER BY i.id DESC LIMIT %s
        """,
        (community_id, before, before, overdue_before, overdue_before, limit),
    )


_UNREADABLE_GROSS = "gross_chf IS NULL OR gross_chf IN ('NaN', 'Infinity', '-Infinity')"


def get_community_billing_ledger(
    community_id: str, start: date, end: date
) -> list[dict]:
    """Aggregate one Zurich calendar year, with a separate total over the same rows."""
    return _read_community_invoice_rows(
        f"""
        WITH scope AS (
            SELECT %s AS community_id, %s::date AS start_on, %s::date AS end_on
        ), periods AS (
            SELECT id, status, prepared_by,
                   date_trunc('month', period_start AT TIME ZONE 'Europe/Zurich')::date AS month
            FROM billing_periods JOIN scope USING (community_id)
            WHERE period_start >= start_on::timestamp AT TIME ZONE 'Europe/Zurich'
              AND period_start < end_on::timestamp AT TIME ZONE 'Europe/Zurich'
        ), invoice_months AS (
            SELECT p.month, i.gross_chf, {_INVOICE_LIFECYCLE_STATE} AS state
            FROM periods p
            JOIN invoices i ON i.billing_period_id = p.id
            JOIN scope s ON s.community_id = i.community_id
            WHERE i.status = 'issued'
            UNION ALL
            SELECT date_trunc('month', legacy.start_on::timestamp)::date,
                   i.gross_chf, {_INVOICE_LIFECYCLE_STATE}
            FROM invoices i JOIN scope s USING (community_id)
            CROSS JOIN LATERAL (VALUES (i.provenance_snapshot->>'period_start')) raw(start_at)
            CROSS JOIN LATERAL (
                SELECT CASE
                    WHEN raw.start_at ~ '^[0-9]{{4}}-[0-9]{{2}}-[0-9]{{2}}$'
                         AND pg_input_is_valid(raw.start_at, 'date')
                    THEN raw.start_at::date
                    WHEN raw.start_at ~ '^[0-9]{{4}}-[0-9]{{2}}-[0-9]{{2}}[T ]'
                         AND pg_input_is_valid(raw.start_at, 'timestamp with time zone')
                    THEN (raw.start_at::timestamptz AT TIME ZONE 'Europe/Zurich')::date
                END AS start_on
            ) legacy
            WHERE i.status = 'issued' AND i.billing_period_id IS NULL
              AND legacy.start_on >= s.start_on AND legacy.start_on < s.end_on
        ), active_invoices AS (
            SELECT month, state, {_UNREADABLE_GROSS} AS unreadable,
                   CASE WHEN NOT ({_UNREADABLE_GROSS}) THEN gross_chf END AS amount
            FROM invoice_months
            WHERE state NOT IN ('cancelled', 'corrected')
        ), invoice_totals AS (
            SELECT month, count(*) AS invoices,
                   bool_or(unreadable) AS amount_unreadable,
                   bool_or(unreadable) FILTER (WHERE state = 'paid') AS paid_unreadable,
                   bool_or(unreadable) FILTER (WHERE state <> 'paid') AS open_unreadable,
                   sum(amount) AS amount,
                   sum(amount) FILTER (WHERE state = 'paid') AS paid,
                   sum(amount) FILTER (WHERE state <> 'paid') AS open,
                   bool_and(state = 'paid') AS all_paid,
                   bool_and(state IN ('delivered', 'paid')) AS all_delivered
            FROM active_invoices
            GROUP BY GROUPING SETS ((month), ())
        ), closed_months AS (
            SELECT month
            FROM invoice_months
            GROUP BY month
            HAVING bool_and(state IN ('cancelled', 'corrected'))
        ), period_months AS (
            SELECT DISTINCT ON (month) month, status, prepared_by
            FROM periods
            ORDER BY month, CASE WHEN status = 'issued' THEN 1 ELSE 0 END, id DESC
        )
        SELECT month, t.invoices, t.amount, t.amount_unreadable, t.paid, t.paid_unreadable,
               t.open, t.open_unreadable, t.all_paid, t.all_delivered, p.prepared_by,
               c.month IS NOT NULL AS all_cancelled,
               COALESCE(p.status, CASE WHEN t.month IS NOT NULL OR c.month IS NOT NULL THEN 'issued' END) AS status
        FROM invoice_totals t FULL JOIN period_months p USING (month)
        FULL JOIN closed_months c USING (month)
        """,
        (community_id, start, end),
    )


def _read_community_invoice_rows(query: str, params: tuple) -> list[dict]:
    try:
        with _get_connection() as conn, conn.cursor() as cur:
            cur.execute(query, params)
            return [dict(row) for row in cur.fetchall()]
    except Exception as e:
        logger.error(f"[DB] Error listing community invoices: {e}")
        raise BillingStoreError("Could not list community invoices") from e


def prepare_invoice_delivery(invoice_id, community_id, actor_id):
    """Reserve one delivery attempt so concurrent/retried posts cannot duplicate it."""
    try:
        with _get_connection() as conn, conn.cursor() as cur:
            invoice = _locked_invoice(cur, invoice_id, community_id)
            if invoice.get("matched_building_id") is None:
                raise billing_lifecycle.InvoiceLifecycleError(
                    "Die ursprüngliche Teilnehmerregistrierung fehlt oder hat sich geändert."
                )
            state = _current_invoice_state(cur, invoice_id)
            if state == "delivered":
                return {"already_delivered": True, "lifecycle_state": state}
            billing_lifecycle.next_state(state, "deliver")
            policy = _policy_dict(invoice.get("policy_snapshot"))
            method = policy.get("delivery_method")
            if method not in {"email", "download"}:
                raise billing_lifecycle.InvoiceLifecycleError(
                    "Die Rechnung hat keine gültige Zustellart."
                )
            if method == "email" and not invoice.get("recipient_email"):
                raise billing_lifecycle.InvoiceLifecycleError(
                    "Für diesen Teilnehmer fehlt eine E-Mail-Adresse."
                )
            cur.execute(
                "SELECT status FROM invoice_delivery_jobs WHERE invoice_id = %s FOR UPDATE",
                (invoice_id,),
            )
            job = cur.fetchone()
            if job and job["status"] == "sent":
                return {"already_delivered": True, "lifecycle_state": "delivered"}
            if job and job["status"] in {"pending", "failed"}:
                return {
                    "confirmation_required": True,
                    "delivery_job_status": job["status"],
                    "lifecycle_state": state,
                }
            if not job:
                cur.execute(
                    """
                    INSERT INTO invoice_delivery_jobs (
                        invoice_id, community_id, delivery_method
                    ) VALUES (%s, %s, %s)
                    """,
                    (invoice_id, community_id, method),
                )
            return {
                "already_delivered": False,
                "delivery_method": method,
                "recipient_email": invoice.get("recipient_email"),
                "recipient_locale": invoice.get("recipient_locale"),
                "invoice_number": invoice["invoice_number"],
            }
    except billing_lifecycle.InvoiceLifecycleError:
        raise
    except Exception as e:
        logger.error(f"[DB] Error preparing invoice delivery: {e}")
        raise BillingStoreError("Could not prepare invoice delivery") from e


def fail_invoice_delivery(invoice_id, community_id, actor_id, error):
    try:
        with _get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                """
                UPDATE invoice_delivery_jobs
                SET status = 'failed', last_error = %s,
                    updated_at = CURRENT_TIMESTAMP
                WHERE invoice_id = %s AND community_id = %s AND status = 'pending'
                RETURNING attempt_count, delivery_method
                """,
                (str(error)[:500], invoice_id, community_id),
            )
            attempt = cur.fetchone()
            if not attempt:
                raise billing_lifecycle.InvoiceLifecycleError(
                    "Es gibt keinen offenen Zustellversuch."
                )
            state = _current_invoice_state(cur, invoice_id)
            _append_invoice_event(
                cur,
                invoice_id=invoice_id,
                community_id=community_id,
                actor_id=actor_id,
                event_type="delivery_failed",
                previous_state=state,
                new_state=state,
                reason=str(error)[:500],
                reference=attempt.get("delivery_method"),
                idempotency_key=f"delivery_failed:{attempt['attempt_count']}",
            )
    except billing_lifecycle.InvoiceLifecycleError:
        raise
    except Exception as e:
        logger.error(f"[DB] Error failing invoice delivery: {e}")
        raise BillingStoreError("Could not record delivery failure") from e


def complete_invoice_delivery(invoice_id, community_id, actor_id):
    try:
        with _get_connection() as conn, conn.cursor() as cur:
            _locked_invoice(cur, invoice_id, community_id)
            state = _current_invoice_state(cur, invoice_id)
            cur.execute(
                "SELECT status FROM invoice_delivery_jobs WHERE invoice_id = %s FOR UPDATE",
                (invoice_id,),
            )
            job = cur.fetchone()
            if state == "delivered" or (job and job["status"] == "sent"):
                return {"already_delivered": True, "lifecycle_state": "delivered"}
            if not job or job["status"] != "pending":
                raise billing_lifecycle.InvoiceLifecycleError(
                    "Die Zustellung wurde nicht vorbereitet."
                )
            new_state = billing_lifecycle.next_state(state, "deliver")
            _append_invoice_event(
                cur,
                invoice_id=invoice_id,
                community_id=community_id,
                actor_id=actor_id,
                event_type="delivered",
                previous_state=state,
                new_state=new_state,
                idempotency_key="delivered",
            )
            cur.execute(
                """
                UPDATE invoice_delivery_jobs
                SET status = 'sent', updated_at = CURRENT_TIMESTAMP
                WHERE invoice_id = %s
                """,
                (invoice_id,),
            )
            return {"already_delivered": False, "lifecycle_state": new_state}
    except billing_lifecycle.InvoiceLifecycleError:
        raise
    except Exception as e:
        logger.error(f"[DB] Error completing invoice delivery: {e}")
        raise BillingStoreError("Could not complete invoice delivery") from e


def confirm_invoice_delivery(invoice_id, community_id, actor_id):
    """Resolve an uncertain external attempt without sending a duplicate."""
    try:
        with _get_connection() as conn, conn.cursor() as cur:
            _locked_invoice(cur, invoice_id, community_id)
            state = _current_invoice_state(cur, invoice_id)
            cur.execute(
                "SELECT status FROM invoice_delivery_jobs WHERE invoice_id = %s FOR UPDATE",
                (invoice_id,),
            )
            job = cur.fetchone()
            if state == "delivered" or (job and job["status"] == "sent"):
                return {"already_delivered": True, "lifecycle_state": "delivered"}
            if not job or job["status"] not in {"pending", "failed"}:
                raise billing_lifecycle.InvoiceLifecycleError(
                    "Es gibt keine unklare Zustellung zum Bestätigen."
                )
            new_state = billing_lifecycle.next_state(state, "deliver")
            _append_invoice_event(
                cur,
                invoice_id=invoice_id,
                community_id=community_id,
                actor_id=actor_id,
                event_type="delivery_confirmed",
                previous_state=state,
                new_state=new_state,
                reason="Zustellung durch Admin bestätigt",
                idempotency_key="delivered",
            )
            cur.execute(
                """
                UPDATE invoice_delivery_jobs
                SET status = 'sent', updated_at = CURRENT_TIMESTAMP
                WHERE invoice_id = %s
                """,
                (invoice_id,),
            )
            return {"already_delivered": False, "lifecycle_state": new_state}
    except billing_lifecycle.InvoiceLifecycleError:
        raise
    except Exception as e:
        logger.error(f"[DB] Error confirming invoice delivery: {e}")
        raise BillingStoreError("Could not confirm invoice delivery") from e


def _transition_invoice(
    invoice_id,
    community_id,
    actor_id,
    event,
    *,
    reason=None,
    reference=None,
    effective_date=None,
):
    reason = reason.strip() if isinstance(reason, str) else reason
    reference = reference.strip() if isinstance(reference, str) else reference
    with _get_connection() as conn, conn.cursor() as cur:
        _locked_invoice(cur, invoice_id, community_id)
        state = _current_invoice_state(cur, invoice_id)
        event_type = {"pay": "paid", "cancel": "cancelled"}[event]
        if state == event_type:
            cur.execute(
                """
                SELECT reason, reference, effective_date
                FROM invoice_lifecycle_events
                WHERE invoice_id = %s AND idempotency_key = %s
                """,
                (invoice_id, event_type),
            )
            existing = cur.fetchone()
            if existing and (
                existing.get("reason"),
                existing.get("reference"),
                existing.get("effective_date"),
            ) == (reason, reference, effective_date):
                return {"lifecycle_state": state, "already_recorded": True}
            raise billing_lifecycle.InvoiceLifecycleError(
                "Dieser Statuswechsel wurde bereits mit anderen Angaben erfasst."
            )
        new_state = billing_lifecycle.next_state(
            state,
            event,
            reason=reason,
            reference=reference,
            effective_date=effective_date,
        )
        _append_invoice_event(
            cur,
            invoice_id=invoice_id,
            community_id=community_id,
            actor_id=actor_id,
            event_type=event_type,
            previous_state=state,
            new_state=new_state,
            idempotency_key=event_type,
            reason=reason,
            reference=reference,
            effective_date=effective_date,
        )
        return {"lifecycle_state": new_state}


def record_invoice_payment(invoice_id, community_id, actor_id, paid_date, reference):
    try:
        return _transition_invoice(
            invoice_id,
            community_id,
            actor_id,
            "pay",
            reference=reference,
            effective_date=paid_date,
        )
    except billing_lifecycle.InvoiceLifecycleError:
        raise
    except Exception as e:
        logger.error(f"[DB] Error recording invoice payment: {e}")
        raise BillingStoreError("Could not record invoice payment") from e


def _lock_payment_booking(cur, community_id):
    # Serialise imports and reviews before reading payment facts or locking invoices.
    cur.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
        (f"payment-booking:{community_id}",),
    )


# Banks can report the same credit on different booking dates around weekends.
_PLAUSIBLE_BOOKING_DAYS = 3


_PAYMENT_PEERS = """
    e.community_id = c.community_id AND e.id <> c.id
    AND e.amount = c.amount AND e.currency = c.currency
    AND e.credit_debit_indicator = c.credit_debit_indicator
"""


def _with_payment_reference_keys(entry, invoice_reference_keys):
    normalise = payment_reconciliation.normalise_payment_reference
    creditor_keys = {
        key for raw in entry.get("creditor_references", ()) if (key := normalise(raw))
    }
    payment_key = normalise(entry["payment_reference"])
    if payment_key in invoice_reference_keys:
        creditor_keys.add(payment_key)
    bank_key = payment_reconciliation.bank_reference_key
    bank_keys = {key for ref in entry["bank_references"] if (key := bank_key(ref))}
    legacy_keys = {
        key for ref in entry.get("legacy_bank_references", ()) if (key := bank_key(ref))
    }
    return {
        **entry,
        "bank_keys": bank_keys,
        "bank_match_keys": bank_keys | legacy_keys,
        "creditor_keys": creditor_keys,
    }


def _payment_match_reasons(left, right):
    reasons = []
    if (
        abs((left["booking_date"] - right["booking_date"]).days)
        <= _PLAUSIBLE_BOOKING_DAYS
    ):
        reasons.append(_N("gleicher Betrag innerhalb von 3 Tagen"))
    if left["bank_match_keys"] & right["bank_match_keys"]:
        reasons.append(_N("gleiche Bankreferenz"))
    if left["creditor_keys"] & right["creditor_keys"]:
        reasons.append(_N("gleiche Zahlungsreferenz"))
    return reasons


def _payment_match_closure(entry, peers):
    """Follow plausible matches only within the already scoped payment group."""
    pending = {row["id"]: row for row in peers}
    queue = deque([entry])
    matches = []
    while queue and pending:
        source = queue.popleft()
        reached = []
        for row in pending.values():
            reasons = _payment_match_reasons(source, row)
            if reasons:
                matches.append(
                    {**row, "reasons": reasons, "indirect": source["id"] != entry["id"]}
                )
                reached.append(row["id"])
        for row_id in reached:
            queue.append(pending.pop(row_id))

    # A bank can report an intervening link without changing the date of the original booking.
    report_counts = Counter(
        (row["booking_date"], ref)
        for row in [entry, *matches]
        for ref in row["bank_keys"]
    )
    for row in matches:
        row["likely_repeat"] = row["booked_invoice_id"] is not None and any(
            report_counts[row["booking_date"], ref] > 1 for ref in row["bank_keys"]
        )
    return sorted(matches, key=lambda row: (not row["likely_repeat"], row["id"]))


def _bank_payment_duplicate(cur, community_id, entry, *, hold_only=False):
    cur.execute(
        f"""
        SELECT e.id, e.booking_date, e.amount, e.currency, e.payment_reference,
               e.servicer_reference, e.bank_references, e.legacy_bank_references,
               e.creditor_references,
               e.match_decision, e.booking_status, e.is_reversal, e.amount_basis,
               e.credit_debit_indicator, i.id AS booked_invoice_id, i.invoice_number, s.source_name,
               COALESCE(e.source_statement_reference, s.statement_reference) AS statement_reference
        FROM bank_statement_entries c
        JOIN bank_statement_entries e ON {_PAYMENT_PEERS}
        JOIN bank_statement_imports s ON s.id=e.statement_import_id AND s.community_id=e.community_id
        LEFT JOIN invoices i ON i.id=e.invoice_id AND i.community_id=e.community_id
                              AND e.match_decision='matched'
        WHERE c.community_id=%s AND c.id=%s
        ORDER BY e.id
        """,
        (community_id, entry["id"]),
    )
    records = cur.fetchall()
    if not records:
        return None
    cur.execute(
        "SELECT invoice_number FROM invoices WHERE community_id=%s", (community_id,)
    )
    normalise = payment_reconciliation.normalise_payment_reference
    invoice_reference_keys = {
        key for row in cur.fetchall() if (key := normalise(row["invoice_number"]))
    }
    entry = _with_payment_reference_keys(entry, invoice_reference_keys)
    peers = (
        _with_payment_reference_keys(row, invoice_reference_keys)
        for row in records
        if payment_reconciliation.is_duplicate_payment_evidence(row)
    )
    if hold_only:
        # A closure exists exactly when the first payment has at least one direct match.
        return any(_payment_match_reasons(entry, peer) for peer in peers)
    matches = _payment_match_closure(entry, peers)
    return (
        payment_reconciliation.BankPaymentDuplicate(matches, entry=entry)
        if matches
        else None
    )


def read_payment_duplicate_review(community_id, entry_id):
    """Read current review facts after the dashboard checks billing access."""
    with _get_connection() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT * FROM bank_statement_entries WHERE community_id=%s AND id=%s",
            (community_id, entry_id),
        )
        entry = cur.fetchone()
        if (
            entry
            and entry["match_decision"] in payment_reconciliation.REVIEWABLE_DECISIONS
        ):
            return _bank_payment_duplicate(cur, community_id, entry)
    return None


def _finalize_bank_payment(
    cur, invoice, entry, community_id, actor_id, key, *, payment_match=None
):
    reference, stand_in = payment_reconciliation.audit_reference(entry)
    if stand_in:
        payment_match = {**(payment_match or {}), "reference_stand_in": stand_in}
    new_state = billing_lifecycle.next_state(
        invoice["lifecycle_state"],
        "pay",
        reference=reference,
        effective_date=entry["booking_date"],
    )
    _append_invoice_event(
        cur,
        invoice_id=invoice["id"],
        community_id=community_id,
        actor_id=actor_id,
        event_type="paid",
        previous_state=invoice["lifecycle_state"],
        new_state=new_state,
        reference=reference,
        effective_date=entry["booking_date"],
        idempotency_key=key,
        payment_match=payment_match,
    )
    invoice["lifecycle_state"] = new_state


def confirm_payment(
    entry_id,
    invoice_id,
    community_id,
    actor_id,
    key,
    *,
    dry_run=False,
    reviewed_duplicates=None,
    person_review=False,
):
    """Review an entry using the same acceptance and audit funnel as import.

    Only a person reviewing in the billing workspace may book a credit without a
    payment reference; its bank servicer reference then stands in for it.
    """
    action = f"payment.confirm:{entry_id}"
    payload = {"invoice_id": invoice_id}
    if reviewed_duplicates is not None:
        payload["reviewed_duplicates"] = reviewed_duplicates
    fingerprint = operator_operations.request_hash(payload)
    with _get_connection() as conn, conn.cursor() as cur:
        if dry_run:
            cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        else:
            _lock_payment_booking(cur, community_id)
        replay = conflict = None
        try:
            if not dry_run:
                replay = operator_operations._replay(
                    cur, community_id, action, key, fingerprint
                )
        except IdempotencyConflict as error:
            conflict = error
        cur.execute(
            "SELECT * FROM bank_statement_entries WHERE id=%s AND community_id=%s"
            + (" FOR UPDATE" if not dry_run else ""),
            (entry_id, community_id),
        )
        entry = cur.fetchone()
        refusal = entry and payment_reconciliation.payment_entry_refusal(entry)
        if (
            entry
            and not refusal
            and not person_review
            and payment_reconciliation.audit_reference(entry)[1]
        ):
            # Checked before replay: another channel must not claim a person's booking.
            raise payment_reconciliation.PaymentMatchRefused("missing_reference")
        if conflict:
            raise conflict
        if replay:
            return replay
        if (
            not entry
            or entry["match_decision"]
            not in payment_reconciliation.REVIEWABLE_DECISIONS
        ):
            return None
        if refusal:
            raise payment_reconciliation.PaymentMatchRefused(refusal)
        duplicate = _bank_payment_duplicate(cur, community_id, entry)
        if duplicate and (dry_run or duplicate.review != reviewed_duplicates):
            raise duplicate
        invoice = _locked_invoice(cur, invoice_id, community_id, locking=not dry_run)
        # Real confirmations see lifecycle commits made while the lock waited.
        # Previews read all validation inputs from the same non-locking snapshot.
        invoice["lifecycle_state"] = _current_invoice_state(cur, invoice_id)
        decision = payment_reconciliation.payment_eligibility(entry, invoice)
        if decision != "matched":
            raise payment_reconciliation.PaymentMatchRefused(
                "invoice_state" if decision == "mismatch" else decision
            )
        payment_match = {"entry_id": entry_id, "decision": "matched"}
        if duplicate:
            payment_match["duplicate_override"] = {
                "reviewed_entry_ids": [entry_id for entry_id, _ in duplicate.review],
                "actor_id": actor_id,
                "decision": "possible duplicate confirmed",
            }
        elif reviewed_duplicates is not None:
            raise billing_lifecycle.InvoiceLifecycleError(
                _N("Prüfen Sie die Buchung erneut.")
            )
        if dry_run:
            return {
                "dry_run": True,
                "eligible": True,
                "invoice_id": invoice_id,
                "lifecycle_state": billing_lifecycle.next_state(
                    invoice["lifecycle_state"],
                    "pay",
                    reference=payment_reconciliation.audit_reference(entry)[0],
                    effective_date=entry["booking_date"],
                ),
            }
        # Invoice identity is shared with dashboard payment transitions.
        lifecycle_key = "paid"
        _finalize_bank_payment(
            cur,
            invoice,
            entry,
            community_id,
            actor_id,
            lifecycle_key,
            payment_match=payment_match,
        )
        cur.execute(
            """UPDATE bank_statement_entries
               SET invoice_id=%s, match_decision='matched',
                   duplicate_reason=NULL WHERE id=%s""",
            (invoice_id, entry_id),
        )
        cur.execute(
            "SELECT id FROM invoice_lifecycle_events WHERE invoice_id=%s AND idempotency_key=%s",
            (invoice_id, lifecycle_key),
        )
        transition_id = cur.fetchone()["id"]
        event_id = enqueue_event(
            cur,
            "payment.match.confirmed",
            str(entry_id),
            community_id,
            {"status": "matched"},
            event_identity=f"transition:{transition_id}",
        )
        response = {
            "id": entry_id,
            "match_decision": "matched",
            "event_id": event_id,
            "replayed": False,
        }
        operator_operations._remember(
            cur, community_id, action, key, fingerprint, response
        )
        return response


def _statement_import_result(cur, import_id, *, duplicate, membership_id, upload_id):
    if upload_id is not None:
        cur.execute(
            """
            INSERT INTO bank_statement_uploads (id, statement_import_id, membership_id, duplicate)
            VALUES (%s, %s, %s, %s)
            """,
            (upload_id, import_id, membership_id, duplicate),
        )
    cur.execute(
        """
                SELECT bank_account, entry_reference, booking_date, amount, currency,
               payment_reference, is_reversal, credit_debit_indicator,
               match_decision, invoice_id,
               decided_at, amount_basis, booking_status, duplicate_reason
        FROM bank_statement_entries
        WHERE statement_import_id = %s ORDER BY id
        """,
        (import_id,),
    )
    return {
        "statement_import_id": import_id,
        "duplicate": duplicate,
        "entries": [dict(row) for row in cur.fetchall()],
    }


def reconcile_bank_statement(
    *,
    community_id,
    actor_id,
    source_name,
    message_type,
    statement_reference,
    fingerprint,
    entries,
    upload_id=None,
):
    """Persist one statement and append paid events for exact unique matches.

    The import, decisions, and lifecycle events share one transaction. Invoice
    candidates are restricted to the supplied community and locked before any
    decision is written.
    """
    try:
        with _get_connection() as conn, conn.cursor() as cur:
            _lock_payment_booking(cur, community_id)
            membership_id = None
            if upload_id is not None:
                cur.execute(
                    """
                    SELECT id FROM community_members
                    WHERE community_id = %s AND building_id = %s AND status = 'confirmed'
                    FOR SHARE
                    """,
                    (community_id, actor_id),
                )
                membership = cur.fetchone()
                if not membership:
                    raise BillingStoreError("Upload membership no longer exists")
                membership_id = membership["id"]
            cur.execute(
                """
                INSERT INTO bank_statement_imports (
                    community_id, actor_id, source_name, message_type,
                    statement_reference, fingerprint
                ) VALUES (%s, %s, %s, %s, %s, %s)
                ON CONFLICT (community_id, fingerprint) DO NOTHING
                RETURNING id
                """,
                (
                    community_id,
                    actor_id,
                    source_name,
                    message_type,
                    statement_reference,
                    fingerprint,
                ),
            )
            imported = cur.fetchone()
            if not imported:
                cur.execute(
                    """
                    SELECT id FROM bank_statement_imports
                    WHERE community_id = %s AND fingerprint = %s
                    """,
                    (community_id, fingerprint),
                )
                return _statement_import_result(
                    cur,
                    cur.fetchone()["id"],
                    duplicate=True,
                    membership_id=membership_id,
                    upload_id=upload_id,
                )
            import_id = imported["id"]
            cur.execute(
                """
                SELECT i.id, i.invoice_number, i.gross_chf
                FROM invoices i
                WHERE i.community_id = %s AND i.status = 'issued'
                ORDER BY i.id
                FOR UPDATE OF i
                """,
                (community_id,),
            )
            invoices = [dict(row) for row in cur.fetchall()]
            cur.execute(
                """SELECT DISTINCT ON (invoice_id) invoice_id,new_state
                   FROM invoice_lifecycle_events WHERE invoice_id=ANY(%s)
                   ORDER BY invoice_id,id DESC""",
                ([invoice["id"] for invoice in invoices],),
            )
            states = {row["invoice_id"]: row["new_state"] for row in cur.fetchall()}
            for invoice in invoices:
                invoice["lifecycle_state"] = states.get(invoice["id"], "issued")
            imported_entries = []
            for entry in entries:
                cur.execute(
                    """
                    INSERT INTO bank_statement_entries (
                        statement_import_id, community_id,
                        entry_reference, booking_date, amount, currency,
                        payment_reference, is_reversal, credit_debit_indicator,
                        match_decision, amount_basis, booking_status,
                        debtor_name, remittance_information, bank_references,
                        source_statement_reference, creditor_references,
                        bank_account, servicer_reference
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 'unmatched', %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    RETURNING id
                    """,
                    (
                        import_id,
                        community_id,
                        entry["entry_reference"],
                        entry["booking_date"],
                        entry["amount"],
                        entry["currency"],
                        entry["payment_reference"],
                        entry["is_reversal"],
                        entry["credit_debit_indicator"],
                        entry.get("amount_basis"),
                        entry.get("booking_status"),
                        entry.get("debtor_name"),
                        entry.get("remittance_information"),
                        list(entry.get("bank_references", ())),
                        entry.get("source_statement_reference"),
                        list(entry.get("creditor_references", ())),
                        entry.get("bank_account", ""),
                        entry.get("servicer_reference"),
                    ),
                )
                imported_entries.append(
                    {
                        **entry,
                        "id": cur.fetchone()["id"],
                        "bank_references": entry.get("bank_references", ()),
                    }
                )

            invoices_by_id = {invoice["id"]: invoice for invoice in invoices}
            for entry in imported_entries:
                match = payment_reconciliation.match_payment(entry, invoices)
                invoice_id, decision = match.invoice_id, match.decision
                duplicate = None
                if decision == "matched" or (
                    decision in payment_reconciliation.REVIEWABLE_DECISIONS
                    and payment_reconciliation.payment_entry_refusal(entry) is None
                ):
                    duplicate = _bank_payment_duplicate(
                        cur, community_id, entry, hold_only=True
                    )
                if duplicate:
                    decision, invoice_id = "mismatch", None
                elif decision == "matched":
                    _finalize_bank_payment(
                        cur,
                        invoices_by_id[invoice_id],
                        entry,
                        community_id,
                        actor_id,
                        f"bank:{import_id}:{entry['entry_reference']}",
                    )
                cur.execute(
                    """UPDATE bank_statement_entries SET invoice_id=%s, match_decision=%s, duplicate_reason=%s
                       WHERE id=%s""",
                    (
                        invoice_id,
                        decision,
                        "possible_duplicate_payment" if duplicate else None,
                        entry["id"],
                    ),
                )
            return _statement_import_result(
                cur,
                import_id,
                duplicate=False,
                membership_id=membership_id,
                upload_id=upload_id,
            )
    except Exception as error:
        logger.error("[DB] Error reconciling bank statement: %s", error)
        raise BillingStoreError("Could not reconcile bank statement") from error


# Keep the aggregate in parity with payment_reconciliation.payment_entry_refusal.
def bank_assignable_sql(alias: str) -> str:
    return f"""
    {alias}.match_decision = ANY(%(reviewable_decisions)s)
    AND {alias}.is_reversal IS FALSE
    AND {alias}.booking_status = 'BOOK'
    AND {alias}.amount_basis IN ('entry', 'reconciled_batch')
    AND {alias}.credit_debit_indicator = 'CRDT'
    AND {alias}.currency = 'CHF'
    AND (
        btrim({alias}.payment_reference, %(bank_reference_whitespace)s) <> ''
        OR btrim({alias}.servicer_reference, %(bank_reference_whitespace)s) <> ''
    )
"""


def bank_assignment_query_parameters() -> dict:
    return {
        "reviewable_decisions": sorted(payment_reconciliation.REVIEWABLE_DECISIONS),
        "bank_reference_whitespace": payment_reconciliation.BANK_REFERENCE_WHITESPACE,
    }


def get_bank_statement_summary(community_id, upload_id, building_id):
    """Summarize one import and apply the workspace's entry eligibility rules."""
    try:
        with _get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                f"""
                WITH statement AS (
                    SELECT i.id, i.source_name, i.imported_at, i.community_id, u.duplicate
                    FROM bank_statement_imports i
                    LEFT JOIN bank_statement_uploads u
                      ON u.id = %(upload)s AND u.statement_import_id = i.id AND u.membership_id = (
                          SELECT m.id FROM community_members m
                          WHERE m.community_id = i.community_id AND m.building_id = %(building)s
                            AND m.status = 'confirmed'
                      )
                    WHERE i.community_id = %(community)s AND (%(upload)s IS NULL OR u.id IS NOT NULL)
                    ORDER BY i.id DESC LIMIT 1
                )
                SELECT s.id, s.source_name, s.imported_at, s.duplicate,
                       count(e.id) AS entries,
                       count(*) FILTER (WHERE e.match_decision = 'matched') AS booked,
                       count(*) FILTER (
                           WHERE e.match_decision = 'matched' AND EXISTS (
                               SELECT 1 FROM invoice_lifecycle_events event
                               WHERE event.community_id = s.community_id
                                 AND event.invoice_id = e.invoice_id
                                 AND event.event_type = 'paid'
                                 AND starts_with(event.idempotency_key, 'bank:' || s.id::text || ':')
                           )
                       ) AS automatic,
                       count(*) FILTER (WHERE {bank_assignable_sql("e")}) AS unassigned
                FROM statement s
                LEFT JOIN bank_statement_entries e
                    ON e.statement_import_id = s.id AND e.community_id = s.community_id
                GROUP BY s.id, s.source_name, s.imported_at, s.duplicate
                """,
                {
                    "community": community_id,
                    "upload": upload_id,
                    "building": building_id,
                    **bank_assignment_query_parameters(),
                },
            )
            summary = cur.fetchone()
            return dict(summary) if summary else None
    except Exception as error:
        logger.error("[DB] Error summarizing statement import: %s", error)
        raise BillingStoreError("Could not summarize statement import") from error


def list_bank_statement_entries(
    community_id,
    limit=200,
    *,
    confirmation_key_prefix=None,
    reviewable=None,
    assignable_only: bool = False,
    before=None,
):
    """Return scoped decisions with replay availability for the caller's key namespace."""
    bounded_limit = max(1, min(int(limit), 500))
    try:
        with _get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                f"""
                SELECT c.*, s.source_name, s.message_type,
                       s.statement_reference, s.fingerprint, s.actor_id,
                       s.imported_at,
                       (SELECT i.invoice_number FROM bank_statement_entries e
                        JOIN invoices i ON i.id=e.invoice_id AND i.community_id=e.community_id
                        WHERE c.match_decision <> 'matched' AND {_PAYMENT_PEERS}
                          AND e.match_decision='matched' AND e.booking_date=c.booking_date
                          AND EXISTS (
                              SELECT 1 FROM unnest(e.bank_references) AS booked(reference)
                              JOIN unnest(c.bank_references) AS reported(reference)
                                ON btrim(booked.reference, %(bank_reference_whitespace)s)
                                 = btrim(reported.reference, %(bank_reference_whitespace)s)
                          )
                        ORDER BY e.id LIMIT 1) AS likely_duplicate_invoice_number,
                       EXISTS (
                           SELECT 1 FROM operator_action_idempotency a
                           WHERE a.community_id=c.community_id
                             AND a.action='payment.confirm:' || c.id::text
                             AND a.idempotency_key=%(confirmation_key_prefix)s || c.id::text
                             AND jsonb_typeof(a.response)='object'
                       ) AS confirmation_replay_available
                FROM bank_statement_entries c
                JOIN bank_statement_imports s ON s.id = c.statement_import_id
                WHERE c.community_id = %(community)s AND s.community_id = %(community)s
                  AND (%(reviewable)s IS NULL OR
                       (c.match_decision = ANY(%(reviewable_decisions)s)) = %(reviewable)s)
                  AND (NOT %(assignable_only)s OR ({bank_assignable_sql("c")}))
                  AND (%(before)s IS NULL OR c.id < %(before)s)
                ORDER BY c.id DESC
                LIMIT %(limit)s
                """,
                {
                    "confirmation_key_prefix": confirmation_key_prefix,
                    "community": community_id,
                    "reviewable": reviewable,
                    "assignable_only": assignable_only,
                    "before": before,
                    "limit": bounded_limit,
                    **bank_assignment_query_parameters(),
                },
            )
            return [dict(row) for row in cur.fetchall()]
    except Exception as error:
        logger.error("[DB] Error listing statement entries: %s", error)
        raise BillingStoreError("Could not list statement entries") from error


def cancel_invoice(invoice_id, community_id, actor_id, reason):
    try:
        return _transition_invoice(
            invoice_id, community_id, actor_id, "cancel", reason=reason
        )
    except billing_lifecycle.InvoiceLifecycleError:
        raise
    except Exception as e:
        logger.error(f"[DB] Error cancelling invoice: {e}")
        raise BillingStoreError("Could not cancel invoice") from e


def correct_invoice(
    original_invoice_id, corrected_invoice_id, community_id, actor_id, reason
):
    """Link a cancelled original to a separately approved replacement invoice."""
    try:
        with _get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, participant_id, invoice_number FROM invoices
                WHERE id IN (%s, %s) AND community_id = %s AND status = 'issued'
                ORDER BY id FOR UPDATE
                """,
                (original_invoice_id, corrected_invoice_id, community_id),
            )
            rows = {row["id"]: dict(row) for row in cur.fetchall()}
            if set(rows) != {original_invoice_id, corrected_invoice_id}:
                raise billing_lifecycle.InvoiceLifecycleError(
                    "Original- oder Ersatzrechnung wurde nicht gefunden."
                )
            original = rows[original_invoice_id]
            corrected = rows[corrected_invoice_id]
            if original["participant_id"] != corrected["participant_id"]:
                raise billing_lifecycle.InvoiceLifecycleError(
                    "Die Ersatzrechnung gehört zu einem anderen Teilnehmer."
                )
            cur.execute(
                """
                SELECT original_invoice_id, corrected_invoice_id, reason
                FROM invoice_corrections
                WHERE original_invoice_id = %s OR corrected_invoice_id = %s
                """,
                (original_invoice_id, corrected_invoice_id),
            )
            existing = cur.fetchone()
            if existing:
                if (
                    existing["original_invoice_id"] == original_invoice_id
                    and existing["corrected_invoice_id"] == corrected_invoice_id
                    and existing["reason"] == reason.strip()
                ):
                    return {"lifecycle_state": "corrected", "already_corrected": True}
                raise billing_lifecycle.InvoiceLifecycleError(
                    "Eine Rechnung ist bereits mit einer Korrektur verknüpft."
                )
            original_state = _current_invoice_state(cur, original_invoice_id)
            corrected_state = _current_invoice_state(cur, corrected_invoice_id)
            new_state = billing_lifecycle.next_state(
                original_state, "correct", reason=reason
            )
            if corrected_state != "issued":
                raise billing_lifecycle.InvoiceLifecycleError(
                    "Die Ersatzrechnung ist nicht verfügbar."
                )
            cur.execute(
                """
                INSERT INTO invoice_corrections (
                    original_invoice_id, corrected_invoice_id,
                    community_id, actor_id, reason
                ) VALUES (%s, %s, %s, %s, %s)
                """,
                (
                    original_invoice_id,
                    corrected_invoice_id,
                    community_id,
                    actor_id,
                    reason.strip(),
                ),
            )
            _append_invoice_event(
                cur,
                invoice_id=original_invoice_id,
                community_id=community_id,
                actor_id=actor_id,
                event_type="corrected",
                previous_state=original_state,
                new_state=new_state,
                reason=reason.strip(),
                reference=corrected["invoice_number"],
                idempotency_key=f"corrected:{corrected_invoice_id}",
            )
            _append_invoice_event(
                cur,
                invoice_id=corrected_invoice_id,
                community_id=community_id,
                actor_id=actor_id,
                event_type="correction_issued",
                previous_state="issued",
                new_state="issued",
                reason=reason.strip(),
                reference=original["invoice_number"],
                idempotency_key=f"corrects:{original_invoice_id}",
            )
            invoice_query_store.record_invoice_query_linkage(
                cur,
                original_invoice_id,
                actor_id,
                corrected["invoice_number"],
            )
            return {"lifecycle_state": new_state, "already_corrected": False}
    except billing_lifecycle.InvoiceLifecycleError:
        raise
    except Exception as e:
        logger.error(f"[DB] Error correcting invoice: {e}")
        raise BillingStoreError("Could not correct invoice") from e


def list_invoice_events(invoice_id, community_id):
    try:
        with _get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                """
                SELECT event_type, actor_id, previous_state, new_state,
                       reason, reference, effective_date, created_at,
                       payment_match->>'reference_stand_in' AS reference_stand_in
                FROM invoice_lifecycle_events
                WHERE invoice_id = %s AND community_id = %s
                ORDER BY id
                """,
                (invoice_id, community_id),
            )
            return [dict(row) for row in cur.fetchall()]
    except Exception as e:
        logger.error(f"[DB] Error listing invoice events: {e}")
        raise BillingStoreError("Could not list invoice events") from e


def list_community_invoice_events(community_id):
    """Load one community's invoice audit in one query for the admin workspace."""
    try:
        with _get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                """
                SELECT e.invoice_id, e.event_type, e.actor_id,
                       e.previous_state, e.new_state, e.reason, e.reference,
                       e.effective_date, e.created_at, e.actor, e.payment_match
                FROM invoice_lifecycle_events e
                JOIN invoices i ON i.id = e.invoice_id
                WHERE e.community_id = %s AND i.community_id = %s
                ORDER BY e.invoice_id, e.id
                """,
                (community_id, community_id),
            )
            return [dict(row) for row in cur.fetchall()]
    except Exception as e:
        logger.error(f"[DB] Error listing community invoice events: {e}")
        raise BillingStoreError("Could not list community invoice events") from e


def list_billing_policies(community_id: str) -> list[dict]:
    """List all policy versions of one community, newest effective date first."""
    try:
        with _get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                """
                SELECT * FROM billing_tariffs
                WHERE community_id = %s
                ORDER BY effective_from DESC, id DESC
                """,
                (community_id,),
            )
            return [dict(row) for row in cur.fetchall()]
    except Exception as e:
        logger.error(f"[DB] Error listing billing policies: {e}")
        raise BillingStoreError("Could not list billing policies") from e


def _locked_registration_codes(cur: BillingCursor) -> dict[str, str]:
    return {
        cast(str, row["building_id"]): cast(str, row["referral_code"])
        for row in cur.fetchall()
    }
