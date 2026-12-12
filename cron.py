# SPDX-License-Identifier: AGPL-3.0-or-later
"""The scheduled-job surface.

No product request ever reaches these routes. Every one of them runs behind
``CRON_SECRET`` and fails closed: an unset secret denies every call, so a
misconfigured deployment cannot silently expose them. A test asserts that
property for the whole blueprint, so an admin-guarded or unguarded route cannot
be added here by accident. The operator surface moved out of ``app.py`` the same
way in #271.
"""

import hmac
import logging
from datetime import UTC, datetime

from flask import Blueprint, abort, current_app, g, jsonify, request

import billing_runner
import database as db
import email_automation
import leg_registry
import operator_api
import sdat_ingestion
import sdat_replies
import solar_forecast_cache
from cantons import SWISS_CANTONS
from security_utils import log_security_event
from store import contact_case, invoice_query, telemetry
from telemetry import TelemetryError

logger = logging.getLogger(__name__)

cron_bp = Blueprint("cron", __name__)


def _require_cron_secret():
    """Cron endpoints fail closed: no CRON_SECRET configured means no access.

    The secret is read from the X-Cron-Secret header only. A query string would
    be written to the access log, so ?secret= is never accepted.
    """
    secret = request.headers.get("X-Cron-Secret") or ""
    configured = current_app.config["CRON_SECRET"]
    if not configured or not hmac.compare_digest(
        secret.encode("utf-8"), configured.encode("utf-8")
    ):
        log_security_event("CRON_ACCESS_DENIED", "Invalid cron secret", "WARNING")
        abort(403)


@cron_bp.route("/api/cron/process-emails", methods=["POST"])
def api_cron_process_emails():
    _require_cron_secret()
    result = email_automation.process_email_queue(app=current_app)
    return jsonify(result)


@cron_bp.route("/api/cron/process-operator-webhooks", methods=["POST"])
def api_cron_process_operator_webhooks():
    _require_cron_secret()
    return jsonify(
        operator_api.dispatch_pending_webhooks(max_attempts=5, batch_size=50)
    )


@cron_bp.route("/api/cron/import-sdat", methods=["POST"])
def api_cron_import_sdat():
    _require_cron_secret()
    result = sdat_ingestion.run_due(db.list_sdat_ingestion_schedules())
    try:
        result["replies"] = sdat_replies.send_configured()
    except Exception as exc:
        logger.warning("SDAT replies not sent: %s", type(exc).__name__)
        result["replies"] = {"status": "error"}
    return jsonify(result)


@cron_bp.route("/api/cron/cleanup-interest", methods=["POST"])
def api_cron_cleanup_interest():
    _require_cron_secret()
    result = db.cleanup_expired_interest()
    if result is None:
        return jsonify({"error": "interest_cleanup_failed"}), 503
    return jsonify(result)


@cron_bp.post("/api/cron/cleanup-telemetry")
def api_cron_cleanup_telemetry():
    _require_cron_secret()
    try:
        return jsonify(telemetry.cleanup())
    except TelemetryError:
        return jsonify({"error": "telemetry_cleanup_failed"}), 503


@cron_bp.post("/api/cron/purge-contact-cases")
def api_cron_purge_contact_cases():
    _require_cron_secret()
    try:
        result = contact_case.purge_closed_cases()
    except contact_case.ContactCaseStoreError:
        logger.exception("Contact case purge failed")
        return jsonify({"error": "contact_case_purge_failed"}), 503
    logger.info(
        "Contact case purge: %d deleted, %d cited kept",
        result["cases_deleted"],
        result["cited_cases_kept"],
    )
    return jsonify(result)


@cron_bp.post("/api/cron/refresh-solar-forecast")
def api_cron_refresh_solar_forecast():
    _require_cron_secret()
    result = solar_forecast_cache.refresh()
    return jsonify(result), 503 if result["state"] == "unavailable" else 200


@cron_bp.route("/api/cron/refresh-public-data", methods=["POST"])
def api_cron_refresh_public_data():
    _require_cron_secret()
    import public_data

    kanton = request.args.get("canton", g.tenant["kanton_code"]).strip().upper()
    if kanton not in SWISS_CANTONS:
        return jsonify({"error": "invalid_canton"}), 400
    result = public_data.refresh_canton(kanton)
    return jsonify(result)


@cron_bp.route("/api/cron/backfill-elcom", methods=["POST"])
def api_cron_backfill_elcom():
    _require_cron_secret()
    import public_data

    year = request.args.get("year", 2026, type=int)
    limit = request.args.get("limit", 25, type=int) or 25
    safe_limit = max(1, min(limit, 200))
    bfs_numbers = db.get_profile_bfs_missing_elcom_tariffs(year=year, limit=safe_limit)

    result = {
        "year": year,
        "limit": safe_limit,
        "candidates": len(bfs_numbers),
        "processed": 0,
        "saved": 0,
        "errors": [],
    }
    for bfs in bfs_numbers:
        result["processed"] += 1
        try:
            tariffs = public_data.fetch_elcom_tariffs(bfs, year=year)
            if tariffs is not None:
                saved, held = public_data.backfill_elcom(bfs, year, tariffs)
                result["saved"] += saved
                if held:
                    result.setdefault("holds", []).append(held)
        except Exception:
            logger.exception("ElCom backfill failed for BFS %s", bfs)
            result["errors"].append({"bfs": bfs, "error": "fetch_failed"})
    return jsonify(result)


@cron_bp.route("/api/cron/process-billing", methods=["POST"])
def api_cron_process_billing():
    _require_cron_secret()

    try:
        communities = db.get_active_communities()
    except db.BillingStoreError:
        logger.error("Billing cron aborted: could not load active communities")
        return jsonify({"status": "error", "error": "billing_store_unavailable"}), 503
    period_start, period_end = billing_runner.previous_complete_month()
    processed = 0
    already_processed = 0
    failures = []
    for community in communities:
        community_id = community["community_id"]
        try:
            result = billing_runner.run_billing_period(
                community_id, period_start, period_end
            )
        except billing_runner.BillingRunError as exc:
            logger.error("Billing run failed for community %s", community_id)
            failure = {"community_id": community_id, "error": exc.code}
            if exc.reason is not None:
                failure["reason"] = exc.reason
            failures.append(failure)
            continue
        if result["status"] == "created":
            processed += 1
        elif result["status"] == "already_processed":
            already_processed += 1
    return jsonify(
        {
            "activated": True,
            "status": "ok" if not failures else "partial_failure",
            "processed": processed,
            "already_processed": already_processed,
            "failed": len(failures),
            "failures": failures,
            "communities": len(communities),
        }
    )


@cron_bp.route("/api/cron/verify-registry-entries", methods=["POST"])
def api_cron_verify_registry_entries():
    _require_cron_secret()

    result = leg_registry.send_verification_nudges(
        base_url=current_app.config["SITE_URL"]
    )
    return jsonify(result)


@cron_bp.route("/api/cron/invoice-query-reminders", methods=["POST"])
def api_cron_invoice_query_reminders():
    _require_cron_secret()
    due = invoice_query.due_invoice_query_reminders(datetime.now(UTC))
    reminded = 0
    for case in due:
        if invoice_query.mark_invoice_query_reminded(case["id"], "system"):
            reminded += 1
    return jsonify({"reminded": reminded})


@cron_bp.post("/api/cron/expire-agent-confirmations")
def expire_agent_confirmations():
    _require_cron_secret()
    return jsonify(expired=db.expire_agent_confirmation_requests())
