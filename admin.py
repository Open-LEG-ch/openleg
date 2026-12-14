# SPDX-License-Identifier: AGPL-3.0-or-later
import csv
import hashlib
import hmac
import io
import json
import logging
import os
import re
import secrets
import time
from datetime import UTC, datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import psycopg2
from flask import (
    Blueprint,
    Response,
    abort,
    current_app,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from redis.exceptions import RedisError

import agentmail_event
import billing_workspace
import calculated_values_intake
import contact_cases
import database as db
import leg_registry
import municipality
import public_data
import sdat_eic
import sdat_ingestion
import utility_intake
import vnb_calculated_values
import vnb_process_directory as directory
import website_changes
from i18n import format_number_label
from i18n import gettext as _
from security_extensions import limiter
from security_utils import log_security_event
from store import contact_case
from translation_markers import gettext_noop

try:
    from svix.webhooks import Webhook, WebhookVerificationError

    HAS_SVIX = True
except ImportError:
    HAS_SVIX = False

admin_bp = Blueprint("admin", __name__)
logger = logging.getLogger(__name__)

_WITHDRAWAL_ERROR_CODES = {
    "invalid_idempotency_key": "invalid_idempotency_key",
    "invalid_reason": "invalid_reason",
    "idempotency_conflict": "idempotency_conflict",
    "delivery_already_retired": "delivery_already_retired",
}
_ASSIGNMENT_ERROR_CODES = {
    "membership_attestation_required": "membership_attestation_required",
    "invalid_source_reference": "invalid_source_reference",
    "invalid_assignment_period": "invalid_assignment_period",
}


# Browser grants cover only the operator pages and moderation forms, never APIs.
_ADMIN_BROWSER_ENDPOINTS = frozenset(
    {
        "admin.admin_ops",
        "admin.admin_set_sdat_sender_eics",
        "admin.admin_billing_workspace",
        "admin.admin_public_data",
        "admin.admin_public_data_payload",
        "admin.admin_review_public_data",
        "admin.admin_registry_approve",
        "admin.admin_registry_reject",
        "admin.admin_municipality_claims",
        "admin.admin_review_municipality_claim",
        "admin.admin_resend_municipality_access",
        "admin.admin_vnb_process_directory",
        "admin.admin_create_vnb_process_entry",
        "admin.admin_vnb_process_entry",
        "admin.admin_update_vnb_process_entry",
        "admin.admin_record_vnb_process_fact",
        "admin.admin_link_vnb_process_entry",
        "admin.admin_unlink_vnb_process_entry",
        "admin.admin_contact_cases",
        "admin.admin_contact_case",
        "admin.admin_reply_contact_case",
        "admin.admin_insert_contact_case_template",
        "admin.admin_resend_contact_case_confirmation",
        "admin.admin_close_contact_case",
        "admin.admin_apply_contact_case_fact",
        "admin.admin_logout",
    }
)
_ADMIN_SESSION_SECONDS = 900


def _admin_fingerprint(token):
    key = current_app.secret_key
    if isinstance(key, str):
        key = key.encode("utf-8")
    return hmac.new(key, token.encode("utf-8"), "sha256").hexdigest()


def _grant_admin_browser(token):
    session["admin_auth"] = _admin_fingerprint(token)
    session["admin_expires"] = time.time() + _ADMIN_SESSION_SECONDS
    session["admin_csrf"] = secrets.token_urlsafe(32)
    session["admin_actor"] = "admin-session:" + secrets.token_urlsafe(18)


def require_admin(*, session_only=False):
    admin_token = os.getenv("ADMIN_TOKEN", "").strip()
    if not admin_token:
        abort(404)
    if "token" in request.args or "token" in request.form:
        abort(400)
    token = request.headers.get("X-Admin-Token") or ""
    if not session_only and hmac.compare_digest(
        token.encode("utf-8"), admin_token.encode("utf-8")
    ):
        if request.endpoint in _ADMIN_BROWSER_ENDPOINTS:
            _grant_admin_browser(admin_token)
        return
    if not token and request.endpoint in _ADMIN_BROWSER_ENDPOINTS:
        proof = session.get("admin_auth", "")
        expires = session.get("admin_expires", 0)
        if (
            isinstance(proof, str)
            and isinstance(expires, (int, float))
            and time.time() < expires
            and hmac.compare_digest(proof, _admin_fingerprint(admin_token))
        ):
            if request.method not in ("GET", "HEAD", "OPTIONS"):
                csrf = session.get("admin_csrf", "")
                submitted = request.form.get("csrf_token", "")
                if not csrf or not hmac.compare_digest(
                    submitted.encode("utf-8"), csrf.encode("utf-8")
                ):
                    abort(403)
            return
    log_security_event("ADMIN_ACCESS_DENIED", "Invalid admin token", "WARNING")
    abort(403)


@admin_bp.route("/admin/login")
def admin_login():
    if not os.getenv("ADMIN_TOKEN", "").strip():
        abort(404)
    return render_template("admin/login.html")


@admin_bp.route("/admin/session", methods=["POST"])
@limiter.limit("5 per minute")
def admin_session():
    # A custom credential header cannot be submitted by a cross-origin HTML form.
    require_admin()
    _grant_admin_browser(os.environ["ADMIN_TOKEN"].strip())
    return redirect("/admin/ops")


@admin_bp.route("/admin/logout", methods=["POST"])
def admin_logout():
    require_admin()
    for key in ("admin_auth", "admin_expires", "admin_csrf", "admin_actor"):
        session.pop(key, None)
    return redirect("/admin/login")


def require_internal_token():
    token = request.headers.get("X-Internal-Token") or ""
    internal_token = os.getenv("INTERNAL_TOKEN", "").strip()
    if not internal_token or not hmac.compare_digest(
        token.encode("utf-8"), internal_token.encode("utf-8")
    ):
        abort(403)


def _latest_snapshot_by_category(snapshots):
    latest = {}
    for snapshot in snapshots:
        latest.setdefault(snapshot.get("category", "uncategorized"), snapshot)
    return latest


_TERRITORY_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")


@admin_bp.route("/admin/sdat-schedules")
def admin_sdat_schedules():
    require_admin()
    return jsonify({"schedules": db.list_sdat_ingestion_schedules()})


@admin_bp.route("/admin/sdat-schedules/<territory>/sender-eics", methods=["POST"])
def admin_set_sdat_sender_eics(territory):
    require_admin(session_only=True)
    actor = session.get("admin_actor")
    if not actor:
        abort(403)
    if not _TERRITORY_RE.fullmatch(territory):
        abort(404)
    raw = request.form.get("sender_eics")
    if raw is None:
        abort(400)
    sender_eics = raw.replace(",", " ").split()
    try:
        saved = db.set_sdat_sender_eics(territory, sender_eics, actor=actor)
    except ValueError:
        abort(
            400,
            description=_(
                "Geben Sie EICs mit 16 Zeichen und gültigem Prüfzeichen ein."
            ),
        )
    if not saved:
        abort(404)
    return redirect("/admin/ops#sdat-import-heading", code=303)


@admin_bp.route("/admin/vnb-calculated-values/<territory>", methods=["GET", "POST"])
def admin_vnb_calculated_values(territory):
    """Import or inspect calculated values without exposing source payloads."""
    require_admin()
    if not _TERRITORY_RE.fullmatch(territory):
        return jsonify({"error": "invalid_territory"}), 400
    if request.method == "GET":
        return jsonify({"deliveries": db.list_calculated_values_deliveries(territory)})
    return calculated_values_intake.receive_json(territory, default_transport="manual")


@admin_bp.route("/admin/vnb-calculated-values/<territory>/e66", methods=["POST"])
def admin_e66_calculated_values(territory):
    require_admin()
    return calculated_values_intake.receive_e66(territory)


@admin_bp.route("/admin/utility-intake-credentials", methods=["GET", "POST"])
def admin_utility_intake_credentials():
    """Issue or list territory-scoped Netzbetreiber intake credentials."""
    require_admin()
    if request.method == "GET":
        client_id = request.args.get("client_id") or None
        return jsonify(
            credentials=[
                utility_intake.public_credential(row)
                for row in db.list_utility_intake_credentials(client_id)
            ]
        )
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify(error="invalid_payload"), 400
    client_id = payload.get("client_id")
    territory = payload.get("territory")
    capabilities = payload.get("capabilities")
    if not isinstance(client_id, str) or not 0 < len(client_id) <= 64:
        return jsonify(error="invalid_client"), 400
    if not isinstance(territory, str) or not _TERRITORY_RE.fullmatch(territory):
        return jsonify(error="invalid_territory"), 400
    if (
        not isinstance(capabilities, list)
        or not capabilities
        or not all(isinstance(item, str) for item in capabilities)
        or not set(capabilities) <= set(db.UTILITY_INTAKE_CAPABILITIES)
    ):
        return jsonify(error="invalid_capabilities"), 400
    token, key_id, digest = utility_intake.new_token()
    try:
        row = db.create_utility_intake_credential(
            client_id,
            territory,
            capabilities,
            key_id=key_id,
            secret_hash=digest,
            created_by="admin-token",
        )
    except db.UtilityIntakeScopeInvalid:
        return jsonify(error="unknown_client_or_territory"), 404
    except psycopg2.Error:
        return jsonify(error="credentials_unavailable"), 503
    response = jsonify(credential=utility_intake.public_credential(row), token=token)
    response.headers["Cache-Control"] = "no-store"
    return response, 201


@admin_bp.post("/admin/utility-intake-credentials/<key_id>/revoke")
def admin_revoke_utility_intake_credential(key_id):
    require_admin()
    try:
        row = db.revoke_utility_intake_credential(key_id, revoked_by="admin-token")
    except psycopg2.Error:
        return jsonify(error="credentials_unavailable"), 503
    if row is None:
        return jsonify(error="credential_not_found"), 404
    return jsonify(credential=utility_intake.public_credential(row))


@admin_bp.route(
    "/admin/vnb-calculated-values/<territory>/<int:delivery_id>/withdrawals",
    methods=["POST"],
)
def admin_withdraw_calculated_values(territory, delivery_id):
    require_admin()
    if not _TERRITORY_RE.fullmatch(territory):
        return jsonify(error="invalid_territory"), 400
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify(error="invalid_payload"), 400
    try:
        result = db.withdraw_calculated_values_delivery(
            territory,
            delivery_id,
            request.headers.get("Idempotency-Key"),
            payload.get("reason"),
        )
    except db.CalculatedValuesLifecycleMissing:
        return jsonify(error="delivery_not_found"), 404
    except db.CalculatedValuesLifecycleConflict as error:
        return jsonify(
            error=_WITHDRAWAL_ERROR_CODES.get(
                str(error), "invalid_calculated_values_request"
            )
        ), 409
    except ValueError as error:
        return jsonify(
            error=_WITHDRAWAL_ERROR_CODES.get(
                str(error), "invalid_calculated_values_request"
            )
        ), 400
    except psycopg2.Error:
        return jsonify(error="calculated_values_unavailable"), 503
    return jsonify(result), 200 if result["replayed"] else 201


@admin_bp.route(
    "/admin/vnb-calculated-values/<territory>/mappings/<metering_point_id>",
    methods=["POST"],
)
def admin_calculated_meter_assignment(territory, metering_point_id):
    require_admin()
    if not _TERRITORY_RE.fullmatch(territory):
        return jsonify(error="invalid_territory"), 400
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify(error="invalid_payload"), 400
    try:
        result = vnb_calculated_values.record_meter_assignment(
            territory, metering_point_id, payload
        )
    except db.CalculatedValuesLifecycleMissing:
        return jsonify(error="meter_mapping_not_found"), 404
    except ValueError as error:
        return jsonify(
            error=_ASSIGNMENT_ERROR_CODES.get(
                str(error), "invalid_calculated_values_request"
            )
        ), 400
    except psycopg2.Error:
        return jsonify(error="calculated_values_unavailable"), 503
    return jsonify(result), 201


@admin_bp.route("/admin/sdat-schedules/<territory>/run", methods=["POST"])
def admin_run_sdat_schedule(territory):
    """Run one tenant now, including same-day recovery after a failure."""
    require_admin()
    schedules = db.list_sdat_ingestion_schedules()
    schedule = next(
        (item for item in schedules if item.get("territory") == territory), None
    )
    if schedule is None:
        abort(404)
    # Use the stored territory for any filesystem work: the request value
    # only selects the row, the row is the trusted source of the path.
    return jsonify(sdat_ingestion.run(schedule["territory"], schedule))


@admin_bp.route("/admin/sdat-schedules/<territory>", methods=["PUT"])
def admin_update_sdat_schedule(territory):
    require_admin()
    if not _TERRITORY_RE.fullmatch(territory):
        return jsonify({"error": "invalid_territory"}), 400
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "invalid_payload"}), 400
    timezone_name = data.get("timezone", "Europe/Zurich")
    try:
        ZoneInfo(timezone_name)
    except (TypeError, ValueError, ZoneInfoNotFoundError):
        return jsonify({"error": "invalid_timezone"}), 400
    local_time = data.get("local_time", "02:00")
    if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", str(local_time)):
        return jsonify({"error": "invalid_local_time"}), 400
    try:
        max_attempts = int(data.get("max_attempts", 3))
        retry_seconds = int(data.get("retry_seconds", 30))
    except (TypeError, ValueError):
        return jsonify({"error": "invalid_retry"}), 400
    if not 1 <= max_attempts <= 5 or not 0 <= retry_seconds <= 300:
        return jsonify({"error": "invalid_retry"}), 400
    local_dir = data.get("local_dir")
    try:
        # Validate without touching the filesystem: the request values are
        # stored first and resolved from the stored schedule at run time.
        sdat_ingestion.validate_tenant_directory(territory, local_dir)
    except sdat_ingestion.IngestionError:
        return jsonify({"error": "invalid_local_dir"}), 400
    schedule = db.upsert_sdat_ingestion_schedule(
        territory,
        {
            "enabled": data.get("enabled") is True,
            "timezone": timezone_name,
            "local_time": local_time,
            "local_dir": local_dir,
            "max_attempts": max_attempts,
            "retry_seconds": retry_seconds,
        },
    )
    local_time_value = schedule.get("local_time")
    if hasattr(local_time_value, "strftime"):
        schedule["local_time"] = local_time_value.strftime("%H:%M")
    return jsonify(schedule)


def _verify_agentmail_request():
    webhook_secret = os.getenv("AGENTMAIL_WEBHOOK_SECRET", "").strip()
    if webhook_secret:
        if not HAS_SVIX:
            abort(503)
        try:
            Webhook(webhook_secret).verify(
                request.get_data(),
                {
                    "svix-id": request.headers.get("svix-id", ""),
                    "svix-timestamp": request.headers.get("svix-timestamp", ""),
                    "svix-signature": request.headers.get("svix-signature", ""),
                },
            )
            return
        except WebhookVerificationError:
            abort(403)
    require_internal_token()


@admin_bp.route("/admin/overview")
def admin_overview():
    require_admin()
    stats = db.get_stats()
    email_stats = db.get_email_stats()
    consented = db.count_consented_buildings()
    municipalities = db.get_all_municipalities()
    return jsonify(
        {
            "platform": "OpenLEG",
            "stats": stats,
            "email_stats": email_stats,
            "consented_buildings": consented,
            "municipalities": len(municipalities),
            "db_available": db.is_db_available(),
        }
    )


@admin_bp.route("/admin/export")
def admin_export():
    require_admin()
    fmt = (request.args.get("format") or "json").lower()
    city_id = request.args.get("city_id")

    buildings = db.get_operator_building_profiles(city_id=city_id)
    if fmt == "csv":
        output = io.StringIO()
        if buildings:
            writer = csv.DictWriter(output, fieldnames=buildings[0].keys())
            writer.writeheader()
            for row in buildings:
                writer.writerow(
                    {
                        key: "'" + value
                        if isinstance(value, str)
                        and value.lstrip().startswith(("=", "+", "-", "@"))
                        else value
                        for key, value in row.items()
                    }
                )
        response = Response(output.getvalue(), mimetype="text/csv")
        response.headers["Content-Disposition"] = (
            "attachment; filename=openleg_export.csv"
        )
        return response
    return jsonify({"records": buildings, "count": len(buildings)})


@admin_bp.route("/api/internal/lea-report", methods=["POST"])
def api_internal_lea_report():
    require_internal_token()
    data = request.get_json(silent=True) or {}
    job_name = data.get("job_name", "unknown")
    summary = data.get("summary", "")
    status = data.get("status", "ok")
    db.save_lea_report(job_name, summary, status)
    return jsonify({"ok": True})


@admin_bp.route("/admin/lea-reports")
def admin_lea_reports():
    require_admin()
    reports = db.get_lea_reports(limit=50)
    return jsonify({"reports": reports})


@admin_bp.route("/api/internal/ops-snapshot", methods=["POST"])
def api_internal_ops_snapshot():
    require_internal_token()
    data = request.get_json(silent=True) or {}
    db.save_ops_snapshot(
        source=data.get("source", "unknown"),
        category=data.get("category", "general"),
        summary_text=data.get("summary", ""),
        status=data.get("status", "ok"),
        payload=data.get("payload") if isinstance(data.get("payload"), dict) else {},
    )
    return jsonify({"ok": True})


@admin_bp.route("/api/internal/agentmail", methods=["POST"])
def api_internal_agentmail():
    _verify_agentmail_request()
    event = agentmail_event.build_thread_event(request.get_json(silent=True))
    if event["event_type"] not in {
        "message.received",
        "message.received.unauthenticated",
        "inbound_email.received",
    }:
        return jsonify({"ok": True, "ignored": True})
    store_failed = False
    try:
        threaded = contact_cases.thread_inbound(event, event["body_text"])
    except contact_case.ContactCaseStoreError:
        # Keep the mail visible in the ops inbox when case storage fails.
        threaded, store_failed = False, True
    if threaded:
        return jsonify({"ok": True})
    event = agentmail_event.snapshot_payload(event)
    summary = event.get("subject") or event.get("from_email") or "Inbound LEA mail"
    saved = db.save_ops_snapshot(
        source="agentmail",
        category="lea_inbox",
        summary_text=summary,
        status="received",
        payload=event,
    )
    if store_failed and not saved:
        # Neither store kept the mail; a 503 makes AgentMail deliver it again.
        return jsonify({"ok": False}), 503
    return jsonify({"ok": True})


def _sdat_reply_summary() -> dict | None:
    """Reply states for the operator, or None when the ledger is unreadable."""
    try:
        return db.sdat_reply_summary(datetime.now(UTC))
    except Exception as exc:
        logger.warning("SDAT reply summary unavailable: %s", type(exc).__name__)
        return None


@admin_bp.route("/admin/ops")
def admin_ops():
    require_admin()
    snapshots = db.get_ops_snapshots(limit=100)
    reports = db.get_lea_reports(limit=20)
    latest = _latest_snapshot_by_category(snapshots)
    pending_registry = leg_registry.annotate_vnb_plausibility(
        db.list_registry_entries(moderation_status="pending")
    )
    registry_needing_municipality = leg_registry.annotate_vnb_plausibility(
        db.list_registry_entries_needing_municipality()
    )
    stale_registry = db.get_registry_entries_needing_verification(
        stale_days=leg_registry.VERIFICATION_STALE_DAYS, limit=1000
    )
    sdat_schedules = db.list_sdat_ingestion_schedules()
    sdat_replies = _sdat_reply_summary()
    interest_records = db.get_operator_interest_records(limit=500)
    response = {
        "latest": latest,
        "snapshots": snapshots[:20],
        "reports": reports,
        "pending_registry": pending_registry,
        "registry_needing_municipality": registry_needing_municipality,
        "sdat_schedules": sdat_schedules,
        "sdat_replies": sdat_replies,
        "interest_records": interest_records,
        "counts": {
            "lea_inbox": sum(1 for s in snapshots if s.get("category") == "lea_inbox"),
            "github_monitor": sum(
                1 for s in snapshots if s.get("category") == "github_monitor"
            ),
            "vnb_monitor": sum(
                1 for s in snapshots if s.get("category") == "vnb_monitor"
            ),
            "stuck_formations": sum(
                1 for s in snapshots if s.get("category") == "stuck_formations"
            ),
            "registry_pending": db.get_registry_pending_count(),
            "registry_stale": len(stale_registry),
            **db.get_operator_interest_counts(),
        },
    }
    if "text/html" in (request.headers.get("Accept") or ""):
        unresolved = [
            entry
            for entry in pending_registry + registry_needing_municipality
            if entry.get("bfs_number") is None
        ]
        if unresolved:
            profiles = db.get_all_municipality_profiles()
            for entry in unresolved:
                entry["municipality_candidates"] = leg_registry.municipality_candidates(
                    entry, profiles
                )
        return render_template(
            "admin/ops.html",
            csrf_token=session["admin_csrf"],
            sdat_sender_settings=db.list_sdat_sender_eics(),
            sdat_eic_message=sdat_eic.message,
            **response,
        )
    return Response(
        json.dumps(response, default=str),
        mimetype="application/json",
    )


@admin_bp.get("/admin/public-data")
def admin_public_data():
    require_admin(session_only=True)
    return render_template(
        "admin/public_data.html",
        batches=db.list_public_data_holds(),
        csrf_token=session["admin_csrf"],
    )


@admin_bp.get("/admin/public-data/<int:batch_id>/payload")
def admin_public_data_payload(batch_id):
    require_admin(session_only=True)
    payload = db.read_public_data_payload(batch_id)
    if payload is None:
        abort(404)
    response = jsonify(payload)
    response.headers["Content-Disposition"] = (
        f'attachment; filename="public-data-{batch_id}.json"'
    )
    return response


@admin_bp.post("/admin/public-data/<int:batch_id>/<any(release,discard):action>")
def admin_review_public_data(batch_id, action):
    require_admin(session_only=True)
    reviewer = "admin:" + session["admin_auth"][:16]
    try:
        outcome = public_data.review_held_batch(batch_id, action, reviewer)
    except (psycopg2.Error, RedisError, RuntimeError):
        abort(503, _("Die Aktion ist fehlgeschlagen. Versuchen Sie es erneut."))
    if outcome == "missing":
        abort(404)
    if outcome == "busy":
        abort(503, _("Die Aktion ist fehlgeschlagen. Versuchen Sie es erneut."))
    if outcome == "conflict":
        abort(409, _("Die Lieferung ist nicht mehr aktuell oder bereits geprüft."))
    log_security_event(
        "PUBLIC_DATA_REFRESH_REVIEWED",
        f"batch_id={batch_id} action={action} reviewer={reviewer}",
    )
    return redirect("/admin/public-data")


@admin_bp.route("/admin/abrechnungen", methods=["GET", "POST"])
def admin_billing_workspace():
    """Render the read-only audit surface for billing drafts."""
    require_admin()
    raw_period_id = request.values.get("period_id")
    try:
        period_id = int(raw_period_id) if raw_period_id is not None else None
    except (TypeError, ValueError):
        abort(404)
    try:
        workspace = billing_workspace.load(period_id=period_id)
    except billing_workspace.BillingPeriodNotFound:
        abort(404)
    except db.BillingStoreError:
        abort(503)
    return render_template(
        "admin/abrechnungen.html",
        csrf_token=session["admin_csrf"],
        **workspace,
        contact_email=os.getenv("ADMIN_EMAIL", "hallo@openleg.ch"),
    )


def _registry_moderation_error(status):
    if status == 409:
        message = _(
            "Dieser Eintrag wurde bereits moderiert. Laden Sie die Übersicht neu."
        )
    else:
        message = _(
            "Wählen Sie eine gültige Gemeinde oder bestätigen Sie «Keine Gemeinde»."
        )
    return render_template("admin/registry_error.html", message=message), status


def _municipality_claims_page(*, error=None, status=200, failed_approval_id=None):
    try:
        claims = db.list_municipality_claims_for_review()
    except psycopg2.Error:
        abort(503)
    if failed_approval_id is not None and any(
        claim["id"] == failed_approval_id
        and claim["status"] == "pending"
        and not claim["has_valid_email"]
        for claim in claims
    ):
        error = _("Diese Anfrage hat eine ungültige E-Mail-Adresse.")
    return render_template(
        "admin/municipality_claims.html",
        claims=claims,
        csrf_token=session["admin_csrf"],
        error=error,
    ), status


@admin_bp.route("/admin/municipality-claims")
def admin_municipality_claims():
    require_admin(session_only=True)
    return _municipality_claims_page()


@admin_bp.route(
    "/admin/municipality-claims/<int:claim_id>/<decision>", methods=["POST"]
)
def admin_review_municipality_claim(claim_id, decision):
    require_admin(session_only=True)
    if decision not in ("approve", "reject"):
        abort(404)
    approve = decision == "approve"
    try:
        reviewed = db.review_municipality_claim(
            claim_id, approve=approve, reviewed_by=_admin_grant_identity()
        )
    except psycopg2.Error:
        abort(503)
    if not reviewed:
        return _municipality_claims_page(
            error=_(
                "Sie können diese Entscheidung für die Anfrage nicht mehr treffen."
            ),
            status=409,
            failed_approval_id=claim_id if approve else None,
        )
    if approve:
        return _send_claim_access_link(reviewed)
    return redirect(url_for("admin.admin_municipality_claims"))


@admin_bp.route("/admin/municipality-claims/<int:claim_id>/resend", methods=["POST"])
def admin_resend_municipality_access(claim_id):
    require_admin(session_only=True)
    try:
        claim = db.get_approved_municipality_claim(claim_id)
    except psycopg2.Error:
        abort(503)
    if not claim:
        abort(404)
    return _send_claim_access_link(claim)


def _send_claim_access_link(claim):
    if not municipality.send_municipality_access_email(claim, claim["email"]):
        return _municipality_claims_page(
            error=_("Der Zugangslink konnte nicht gesendet werden."), status=503
        )
    return redirect(url_for("admin.admin_municipality_claims"))


def _admin_grant_identity():
    # The shared admin credential identifies a grant, not an individual operator.
    return "admin:" + hashlib.sha256(session["admin_auth"].encode("ascii")).hexdigest()


# The VNB process directory is private: only these session-only admin pages
# read or write it.
def _vnb_process_directory_page(*, error=None, status=200, form=None):
    try:
        entries = db.list_vnb_process_entries()
    except psycopg2.Error:
        abort(503)
    return render_template(
        "admin/vnb_process_directory.html",
        entries=entries,
        csrf_token=session["admin_csrf"],
        error=error,
        form=form or {},
    ), status


def _vnb_process_entry_page(entry_id, *, error=None, status=200, form=None):
    try:
        entry = db.get_vnb_process_entry(entry_id)
    except psycopg2.Error:
        abort(503)
    if entry is None:
        abort(404)
    return render_template(
        "admin/vnb_process_entry.html",
        entry=entry,
        facts=directory.current_facts(entry["facts"]),
        directory=directory,
        today=_zurich_today().isoformat(),
        csrf_token=session["admin_csrf"],
        error=error,
        form=form or {},
    ), status


def _zurich_today():
    return datetime.now(ZoneInfo("Europe/Zurich")).date()


_DUPLICATE_VNB_ENTRY = gettext_noop("Für diesen VNB gibt es bereits einen Eintrag.")


@admin_bp.route("/admin/vnb-process-directory")
def admin_vnb_process_directory():
    require_admin(session_only=True)
    return _vnb_process_directory_page()


@admin_bp.route("/admin/vnb-process-directory", methods=["POST"])
def admin_create_vnb_process_entry():
    require_admin(session_only=True)
    try:
        name, operator = directory.parse_entry(request.form)
        entry_id = db.create_vnb_process_entry(
            name, operator, created_by=_admin_grant_identity()
        )
    except directory.InvalidInput as exc:
        return _vnb_process_directory_page(
            error=_(str(exc)), status=400, form=request.form
        )
    except db.VnbProcessEntryExists:
        return _vnb_process_directory_page(
            error=_(_DUPLICATE_VNB_ENTRY), status=409, form=request.form
        )
    except psycopg2.Error:
        abort(503)
    return redirect(url_for("admin.admin_vnb_process_entry", entry_id=entry_id))


@admin_bp.route("/admin/vnb-process-directory/<int:entry_id>")
def admin_vnb_process_entry(entry_id):
    require_admin(session_only=True)
    return _vnb_process_entry_page(entry_id)


@admin_bp.route("/admin/vnb-process-directory/<int:entry_id>", methods=["POST"])
def admin_update_vnb_process_entry(entry_id):
    require_admin(session_only=True)
    try:
        name, operator = directory.parse_entry(request.form)
        updated = db.update_vnb_process_entry(entry_id, name, operator)
    except directory.InvalidInput as exc:
        return _vnb_process_entry_page(
            entry_id, error=_(str(exc)), status=400, form=request.form
        )
    except db.VnbProcessEntryExists:
        return _vnb_process_entry_page(
            entry_id, error=_(_DUPLICATE_VNB_ENTRY), status=409, form=request.form
        )
    except psycopg2.Error:
        abort(503)
    if not updated:
        abort(404)
    return redirect(url_for("admin.admin_vnb_process_entry", entry_id=entry_id))


@admin_bp.route("/admin/vnb-process-directory/<int:entry_id>/facts", methods=["POST"])
def admin_record_vnb_process_fact(entry_id):
    require_admin(session_only=True)
    try:
        fact = directory.parse_fact(request.form, today=_zurich_today())
        version = db.record_vnb_process_fact(
            entry_id, fact, recorded_by=_admin_grant_identity()
        )
    except directory.InvalidInput as exc:
        return _vnb_process_entry_page(
            entry_id, error=_(str(exc)), status=400, form=request.form
        )
    except psycopg2.Error:
        abort(503)
    if version is None:
        abort(404)
    return redirect(url_for("admin.admin_vnb_process_entry", entry_id=entry_id))


@admin_bp.route("/admin/vnb-process-directory/<int:entry_id>/links", methods=["POST"])
def admin_link_vnb_process_entry(entry_id):
    require_admin(session_only=True)
    try:
        community_id = directory.parse_community_id(request.form)
        linked = db.link_vnb_process_entry(
            community_id, entry_id, linked_by=_admin_grant_identity()
        )
    except directory.InvalidInput as exc:
        return _vnb_process_entry_page(entry_id, error=_(str(exc)), status=400)
    except psycopg2.Error:
        abort(503)
    if not linked:
        return _vnb_process_entry_page(
            entry_id,
            error=_("Diese LEG existiert nicht."),
            status=400,
        )
    return redirect(url_for("admin.admin_vnb_process_entry", entry_id=entry_id))


@admin_bp.route("/admin/vnb-process-directory/<int:entry_id>/unlink", methods=["POST"])
def admin_unlink_vnb_process_entry(entry_id):
    require_admin(session_only=True)
    try:
        community_id = directory.parse_community_id(request.form)
        db.unlink_vnb_process_entry(community_id, entry_id)
    except directory.InvalidInput as exc:
        return _vnb_process_entry_page(entry_id, error=_(str(exc)), status=400)
    except psycopg2.Error:
        abort(503)
    return redirect(url_for("admin.admin_vnb_process_entry", entry_id=entry_id))


def _require_contact_case_admin():
    # The case pages also read the VNB process directory, so the admin
    # session check comes first, like on every directory page.
    require_admin(session_only=True)
    # Without AgentMail sending there are no contact cases to administer.
    if not contact_cases.enabled():
        abort(404)


def _contact_case_or_404(case_id):
    try:
        case = contact_case.get_case(case_id)
    except contact_case.ContactCaseStoreError:
        abort(503)
    if case is None:
        abort(404)
    return case


def _contact_case_page(
    case, *, error=None, status=200, draft="", template=None, fact_form=None
):
    try:
        messages = contact_case.list_messages(case["id"])
        events = contact_case.list_events(case["id"])
    except contact_case.ContactCaseStoreError:
        abort(503)
    try:
        entries = db.list_vnb_process_entries()
        cited_facts = [
            directory.shown_fact(fact)
            for fact in db.list_vnb_process_facts_citing_case(case["id"])
        ]
    except psycopg2.Error:
        abort(503)
    return render_template(
        "admin/contact_case.html",
        case=case,
        messages=messages,
        events=events,
        topic_title=contact_cases.topic_title(case["topic"]),
        mail=contact_cases.topic_mail(case["topic"]),
        field_links=contact_cases.field_links(case["topic"]),
        reply_templates=contact_cases.reply_templates(case),
        operations=contact_cases.allowed_operations(case),
        reply_max_chars=contact_cases.REPLY_MAX_CHARS,
        selected_template=template,
        csrf_token=session["admin_csrf"],
        error=error,
        draft=draft,
        directory=directory,
        vnb_entries=entries,
        cited_facts=cited_facts,
        fact_form=fact_form or {},
        today=_zurich_today().isoformat(),
    ), status


@admin_bp.post("/api/internal/website-changes")
def api_internal_website_change():
    require_internal_token()
    # Without AgentMail sending there are no contact cases to open.
    if not contact_cases.enabled():
        abort(404)
    try:
        report = website_changes.parse(request.get_json(silent=True))
    except website_changes.InvalidReport as refused:
        status = 422 if refused.error == "personal_data" else 400
        return jsonify({"error": refused.error, "field": refused.field}), status
    try:
        # The monitor learns whether the entry exists and nothing else.
        if report["entry_id"] is not None and not db.vnb_process_entry_exists(
            report["entry_id"]
        ):
            return jsonify({"error": "unknown_entry", "field": "entry_id"}), 400
    except psycopg2.Error:
        abort(503)
    try:
        case, created = website_changes.open_case(report)
    except contact_case.ContactCaseStoreError:
        abort(503)
    return jsonify({"ok": True, "created": created, "reference": case["reference"]}), (
        201 if created else 200
    )


@admin_bp.get("/admin/contact-cases")
def admin_contact_cases():
    _require_contact_case_admin()
    status = request.args.get("status") or None
    topic = request.args.get("topic") or None
    if status not in (None, *contact_case.STATUSES):
        status = None
    if topic not in (None, *contact_cases.ADMIN_TOPICS):
        topic = None
    try:
        cases = contact_case.list_cases(status=status, topic=topic)
        counts = contact_case.count_cases()
    except contact_case.ContactCaseStoreError:
        abort(503)
    return render_template(
        "admin/contact_cases.html",
        cases=cases,
        counts=counts,
        topics=contact_cases.ADMIN_TOPICS,
        topic_mail=contact_cases.topic_mail,
        field_links=contact_cases.field_links,
        statuses=contact_case.STATUSES,
        selected_status=status,
        selected_topic=topic,
    )


@admin_bp.get("/admin/contact-cases/<int:case_id>")
def admin_contact_case(case_id):
    _require_contact_case_admin()
    case = _contact_case_or_404(case_id)
    # A chosen template prefills the reply; the admin edits it before sending.
    key = request.args.get("template") or None
    if contact_cases.REPLY not in contact_cases.allowed_operations(case):
        key = None
    draft = contact_cases.render_reply_template(case, key) if key else None
    if draft is None:
        key, draft = None, ""
    return _contact_case_page(case, draft=draft, template=key)


@admin_bp.post("/admin/contact-cases/<int:case_id>/template")
def admin_insert_contact_case_template(case_id):
    _require_contact_case_admin()
    case = _contact_case_or_404(case_id)
    # Inserting appends to what the admin already typed instead of replacing it.
    # Keep leading indentation; only trailing blank space goes.
    typed = (request.form.get("body") or "").replace("\r\n", "\n").rstrip()
    if not typed.strip():
        typed = ""
    if contact_cases.reply_refusal(case) is contact_cases.Outcome.CASE_CLOSED:
        return _contact_case_page(
            case,
            error=_(
                "Der Fall wurde inzwischen geschlossen. Ihr Entwurf wurde nicht "
                "gesendet und steht unten zum Kopieren bereit."
            ),
            status=409,
            draft=typed,
        )
    key = request.form.get("template") or None
    text = contact_cases.render_reply_template(case, key) if key else None
    if text is None:
        return _contact_case_page(case, draft=typed)
    draft = f"{typed}\n\n{text}" if typed else text
    return _contact_case_page(case, draft=draft, template=key)


def _answered_message_id():
    """The newest message log id the reply form showed, or None."""
    value = request.form.get("answers", "")
    # Any id the BIGINT log id column can hold.
    if value.isascii() and value.isdigit() and len(value) <= 19:
        number = int(value)
        if number < 2**63:
            return number
    return None


@admin_bp.post("/admin/contact-cases/<int:case_id>/reply")
def admin_reply_contact_case(case_id):
    _require_contact_case_admin()
    case = _contact_case_or_404(case_id)
    try:
        result = contact_cases.reply(
            case, request.form.get("body"), last_seen=_answered_message_id()
        )
    except contact_case.ContactCaseStoreError:
        abort(503)
    outcome = result.outcome
    if outcome is contact_cases.Outcome.DONE:
        return redirect(url_for("admin.admin_contact_case", case_id=case_id), code=303)
    if outcome in (contact_cases.Outcome.NO_MAIL, contact_cases.Outcome.NO_SUBMITTER):
        abort(409)
    if outcome is contact_cases.Outcome.REPLY_TEXT_INVALID:
        error = _(
            "Schreiben Sie eine Antwort mit höchstens %(limit)s Zeichen.",
            limit=format_number_label(contact_cases.REPLY_MAX_CHARS),
        )
        status = 422
    elif outcome is contact_cases.Outcome.UNFILLED_PLACEHOLDER:
        error = _(
            "Ersetzen Sie den Platzhalter %(placeholder)s, bevor Sie die "
            "Antwort senden.",
            placeholder=result.placeholder,
        )
        status = 422
    elif outcome is contact_cases.Outcome.SEND_FAILED:
        error, status = _("Die Antwort konnte nicht gesendet werden."), 503
    else:  # CASE_CLOSED or NO_THREAD
        error = _(
            "Für diesen Fall gibt es keinen offenen E-Mail-Verlauf. Senden "
            "Sie zuerst die Bestätigung erneut."
        )
        status = 409
    return _contact_case_page(case, error=error, status=status, draft=result.text)


@admin_bp.post("/admin/contact-cases/<int:case_id>/facts")
def admin_apply_contact_case_fact(case_id):
    """Record what a case says as a directory fact, citing the case.

    This admin action is the only way a contact case reaches the directory.
    The case's status and message log stay as they are.
    """
    _require_contact_case_admin()
    case = _contact_case_or_404(case_id)
    try:
        entry_id = directory.parse_entry_id(request.form)
        fact = directory.parse_fact(
            request.form, today=_zurich_today(), case_id=case_id
        )
        version = db.record_vnb_process_fact(
            entry_id, fact, recorded_by=_admin_grant_identity()
        )
    except directory.InvalidInput as exc:
        version, error = None, _(str(exc))
    except db.VnbProcessSourceCaseMissing:
        abort(404)
    except psycopg2.Error:
        abort(503)
    else:
        error = _("Bitte wählen Sie gültige Werte aus.") if version is None else None
    if error:
        return _contact_case_page(case, error=error, status=400, fact_form=request.form)
    return redirect(url_for("admin.admin_contact_case", case_id=case_id), code=303)


@admin_bp.post("/admin/contact-cases/<int:case_id>/close")
def admin_close_contact_case(case_id):
    _require_contact_case_admin()
    case = _contact_case_or_404(case_id)
    try:
        result = contact_cases.close(case, last_seen=_answered_message_id())
    except contact_case.ContactCaseStoreError:
        abort(503)
    if result.outcome is contact_cases.Outcome.NEWER_INBOUND:
        return _contact_case_page(
            _contact_case_or_404(case_id),
            error=_(
                "Seit dem Laden der Seite ist eine neue Nachricht eingegangen. "
                "Lesen Sie sie, bevor Sie den Fall schliessen."
            ),
            status=409,
        )
    return redirect(url_for("admin.admin_contact_case", case_id=case_id), code=303)


@admin_bp.post("/admin/contact-cases/<int:case_id>/resend-confirmation")
def admin_resend_contact_case_confirmation(case_id):
    _require_contact_case_admin()
    case = _contact_case_or_404(case_id)
    try:
        result = contact_cases.resend_confirmation(case)
    except contact_case.ContactCaseStoreError:
        abort(503)
    if result.outcome in (
        contact_cases.Outcome.NO_MAIL,
        contact_cases.Outcome.NO_SUBMITTER,
    ):
        abort(409)
    if result.outcome is contact_cases.Outcome.SEND_FAILED:
        return _contact_case_page(
            _contact_case_or_404(case_id),
            error=_("Die Bestätigung konnte nicht gesendet werden."),
            status=503,
        )
    # Done, or another attempt is sending right now; the case page shows it.
    return redirect(url_for("admin.admin_contact_case", case_id=case_id), code=303)


@admin_bp.route("/admin/registry/<int:entry_id>/approve", methods=["POST"])
def admin_registry_approve(entry_id):
    require_admin()
    choices = request.form.getlist("municipality")
    manual_choices = request.form.getlist("manual_bfs_number")
    choice = choices[0].strip() if choices else ""
    manual_bfs = manual_choices[0].strip() if manual_choices else ""
    if len(choices) > 1 or len(manual_choices) > 1 or (choice and manual_bfs):
        return _registry_moderation_error(422)

    without_municipality = choice == "none"
    bfs_value = "" if without_municipality else (choice or manual_bfs)
    if bfs_value and not re.fullmatch(r"[1-9][0-9]{0,3}", bfs_value):
        return _registry_moderation_error(422)
    bfs_number = int(bfs_value) if bfs_value else None
    try:
        outcome = db.publish_registry_entry(
            entry_id, bfs_number, without_municipality=without_municipality
        )
    except psycopg2.Error:
        abort(503)
    if outcome != "published":
        return _registry_moderation_error(409 if outcome == "stale" else 422)
    return redirect("/admin/ops")


@admin_bp.route("/admin/registry/<int:entry_id>/reject", methods=["POST"])
def admin_registry_reject(entry_id):
    require_admin()
    reason = (request.form.get("reason") or "").strip()
    try:
        rejected = db.update_registry_entry_moderation(entry_id, "rejected", reason)
    except psycopg2.Error:
        abort(503)
    if not rejected:
        return _registry_moderation_error(409)
    return redirect("/admin/ops")


@admin_bp.route("/api/email/stats")
def api_email_stats():
    require_admin()
    return jsonify(db.get_email_stats())
