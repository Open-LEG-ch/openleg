# SPDX-License-Identifier: AGPL-3.0-or-later
"""Private, community-scoped operator API and signed event delivery."""

from __future__ import annotations

import hashlib
import hmac
import http.client
import io
import json
import logging
import os
import secrets
import socket
import ssl
import time
import urllib.error
from datetime import UTC, date, datetime
from functools import wraps
from ipaddress import IPv4Address, ip_address, ip_network
from pathlib import Path
from urllib.parse import urlparse

from flask import (
    Blueprint,
    Response,
    current_app,
    g,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from psycopg2.errors import DeadlockDetected, SerializationFailure

import community_access
import database as db
import formation_wizard
import operator_actor
import operator_request
import payment_reconciliation
import sdat_ingestion
import vnb_exchange
from operator_errors import ErrorCode
from security_extensions import RATE_LIMIT_ANONYMOUS_READ, limiter

logger = logging.getLogger(__name__)

API_SCHEMA_VERSION = "operator-api/1"
EVENT_SCHEMA_VERSION = "operator-event/1"
MAX_WEBHOOK_BATCH_SIZE = 100
SANDBOX_WEBHOOK_URL = "https://sonnwil-simulation.invalid/webhook"
CAPABILITIES = frozenset(
    {
        "formation.read",
        "formation.mutate",
        "membership.read",
        "membership.mutate",
        "metering.read",
        "metering.mutate",
        "billing.read",
        "cases.read",
        "cases.mutate",
        "payments.read",
        "payments.mutate",
    }
)
operator_api_bp = Blueprint("operator_api", __name__)


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _new_secret(prefix: str) -> str:
    return prefix + secrets.token_urlsafe(32)


def _webhook_secret(
    client_id: str, signing_key: str | None = None, version: int = 1
) -> str:
    """Reproduce legacy secrets; live credentials use stored random secrets."""
    key = signing_key or current_app.config["SECRET_KEY"]
    # Version 1 was issued before secret rotation existed. Preserve its exact
    # derivation so an upgrade does not invalidate installed webhook receivers.
    identity = f"openleg-webhook-v1:{client_id}"
    if int(version) != 1:
        identity += f":{int(version)}"
    digest = hmac.new(
        key.encode(),
        identity.encode(),
        hashlib.sha256,
    )
    return "olwhsec_" + digest.hexdigest()


def sign_webhook(body: bytes, secret: str) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def verify_webhook_signature(body: bytes, signature: str, secret: str) -> bool:
    return isinstance(signature, str) and hmac.compare_digest(
        sign_webhook(body, secret), signature
    )


def _json_default(value):
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    raise TypeError


def _error(message, status, code=None, *, field=None, matching_entry_ids=None):
    code = (
        code
        or {
            400: ErrorCode.INVALID_REQUEST,
            401: ErrorCode.INVALID_CREDENTIAL,
            403: ErrorCode.CAPABILITY_DENIED,
            404: ErrorCode.NOT_FOUND,
            409: ErrorCode.CONFLICT,
            429: ErrorCode.RATE_LIMITED,
            503: ErrorCode.UNAVAILABLE,
        }[status]
    )
    body = {
        "error": message,
        "schema_version": API_SCHEMA_VERSION,
        "code": code.value,
        "retryable": status in (429, 503),
    }
    if field is not None:
        body["field"] = field
    if matching_entry_ids is not None:
        body["matching_entry_ids"] = matching_entry_ids
    response = jsonify(body)
    response.status_code = status
    response.headers.update(
        {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}
    )
    return response


def _retryable_submission_errors(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        try:
            return view(*args, **kwargs)
        except (DeadlockDetected, SerializationFailure):
            return _error("Submission temporarily unavailable; retry", 503)

    return wrapped


def require_operator(capability):
    def decorator(view):
        @wraps(view)
        def wrapped(community_id, *args, **kwargs):
            header = request.headers.get("Authorization", "")
            if not header.startswith("Bearer "):
                return _error(
                    "Authentication required", 401, ErrorCode.AUTHENTICATION_REQUIRED
                )
            client = db.get_operator_api_client_by_token_hash(
                _token_hash(header.removeprefix("Bearer ").strip())
            )
            if not client:
                return _error("Invalid or revoked credential", 401)
            if client["community_id"] != community_id:
                return _error("Resource not found", 404)
            if capability not in set(client.get("capabilities") or []):
                return _error("Capability denied", 403)
            if not db.operator_creator_is_confirmed_admin(
                community_id, client["created_by"]
            ):
                return _error("Forbidden", 403)
            if not db.claim_operator_api_usage(
                client["id"], request.path, int(client["rate_limit_per_hour"])
            ):
                response = _error("Rate limit exceeded", 429)
                response.headers["Retry-After"] = "3600"
                return response
            g.operator_client = client
            with operator_actor.acting_as(client):
                return view(community_id, *args, **kwargs)

        return wrapped

    return decorator


@operator_api_bp.after_request
def private_api_headers(response):
    response.headers.update(
        {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}
    )
    return response


@operator_api_bp.get("/api/operator/v1/openapi.yaml")
@limiter.limit(
    RATE_LIMIT_ANONYMOUS_READ, methods=["GET", "HEAD"], override_defaults=False
)
def openapi_spec():
    """Serve the committed operator API contract."""
    path = Path(__file__).parent / "docs/openapi/operator-v1.yaml"
    return Response(path.read_bytes(), content_type="application/yaml")


@operator_api_bp.get("/api/operator/v1/communities/<community_id>/formation")
@require_operator("formation.read")
def formation_status(community_id):
    return jsonify(
        schema_version=API_SCHEMA_VERSION,
        submissions=[
            _safe_formation(row) for row in db.list_vnb_submission_cases(community_id)
        ],
    )


def _submit_vnb(kind, command, *, dry_run=False):
    submit = (
        vnb_exchange.submit_formation
        if kind == "formation"
        else vnb_exchange.submit_membership_mutation
    )
    if dry_run or g.operator_client.get("actor_kind") != "agent":
        return submit(command, **({"dry_run": True} if dry_run else {}))
    row = (
        db.find_settled_agent_mutation_request(command, g.operator_client)
        if kind == "membership"
        else None
    )
    if row is not None:
        # A decided request answers before today's facts are previewed.
        return _pending_response(command, row)
    preview = submit(command, dry_run=True)
    if preview.canonical_payload is not None:
        row = db.create_agent_confirmation_request(
            kind, command, g.operator_client, preview
        )
    elif kind != "membership":
        raise db.VnbSubmissionConflict("Preview without facts")
    else:
        # Only an exact replay of a recorded membership mutation previews
        # without facts. A request from this flow answers for itself, with the
        # same credential and intent checks as a new one.
        row = db.find_agent_mutation_confirmation(command, g.operator_client, preview)
        if row is None:
            # Recorded outside this flow: nothing new would reach the VNB, so
            # no request is created; the agent reads the recorded outcome.
            return vnb_exchange.recorded_mutation_outcome(command)
    return _pending_response(command, row)


def _pending_response(command, row):
    return {
        "state": row["state"],
        "request_id": row["request_id"],
        "payload_fingerprint": row["payload_fingerprint"],
        "confirmation_url": f"/leg/community/{command.community_id}/operator-api/confirmations/{row['request_id']}",
    }


@operator_api_bp.post(
    "/api/operator/v1/communities/<community_id>/formation/submissions"
)
@_retryable_submission_errors
@require_operator("formation.mutate")
def submit_formation(community_id):
    try:
        dry_run = operator_request.parse_dry_run(
            request.args, request.get_json(silent=True)
        )
    except ValueError:
        return _error("Invalid dry_run option", 400)
    try:
        outcome = _submit_vnb(
            "formation",
            vnb_exchange.FormationSubmission(
                community_id, g.operator_client["created_by"]
            ),
            **({"dry_run": True} if dry_run else {}),
        )
    except vnb_exchange.FormationSubmissionForbidden:
        return _error("Formation submission denied", 403)
    except (vnb_exchange.FormationSubmissionInvalid, db.VnbSubmissionConflict) as exc:
        # Domain messages stay internal; the public error vocabulary is fixed.
        return _error("Formation submission invalid or conflicting", 409, exc.reason)
    except db.VnbExchangeStoreError:
        return _error("Formation submission unavailable", 503)
    if isinstance(outcome, dict):
        return jsonify(schema_version=API_SCHEMA_VERSION, **outcome), 202
    if dry_run:
        return jsonify(
            schema_version=API_SCHEMA_VERSION,
            **{
                key: getattr(outcome, key)
                for key in ("intended_action", "payload_fingerprint", "recipient")
            },
        )
    return jsonify(
        schema_version=API_SCHEMA_VERSION,
        state=outcome.state,
        case_id=outcome.case_id,
        event_id=outcome.event_id,
    ), 202


@operator_api_bp.get("/api/operator/v1/communities/<community_id>/membership-mutations")
@require_operator("membership.read")
def membership_mutations(community_id):
    return jsonify(
        schema_version=API_SCHEMA_VERSION,
        mutations=[
            _safe_membership(row) for row in db.list_vnb_mutations(community_id)
        ],
    )


@operator_api_bp.post(
    "/api/operator/v1/communities/<community_id>/membership-mutations"
)
@_retryable_submission_errors
@require_operator("membership.mutate")
def submit_membership_mutation(community_id):
    try:
        dry_run = operator_request.parse_dry_run(
            request.args, request.get_json(silent=True)
        )
    except ValueError:
        return _error("Invalid dry_run option", 400)
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return _error("JSON object required", 400)
    try:
        outcome = _submit_vnb(
            "membership",
            vnb_exchange.ParticipantMutationSubmission(
                str(payload.get("mutation_id", "")),
                community_id,
                str(payload.get("participant_id", "")),
                g.operator_client["created_by"],
                str(payload.get("mutation_type", "")),
                str(payload.get("effective_date", "")),
                str(payload.get("source_agreement_id", "")),
                payload.get("after") if isinstance(payload.get("after"), dict) else {},
            ),
            **({"dry_run": True} if dry_run else {}),
        )
    except vnb_exchange.FormationSubmissionForbidden:
        return _error("Membership mutation denied", 403)
    except (
        vnb_exchange.ParticipantMutationInvalid,
        ValueError,
        db.VnbSubmissionConflict,
    ) as exc:
        # Domain messages stay internal; the public error vocabulary is fixed.
        return _error(
            "Membership mutation invalid or conflicting",
            409,
            getattr(exc, "reason", ErrorCode.INVALID_MEMBERSHIP),
        )
    except db.VnbExchangeStoreError:
        return _error("Membership mutation unavailable", 503)
    if isinstance(outcome, dict):
        return jsonify(schema_version=API_SCHEMA_VERSION, **outcome), 202
    if dry_run:
        return jsonify(
            schema_version=API_SCHEMA_VERSION,
            **{
                key: getattr(outcome, key)
                for key in ("intended_action", "payload_fingerprint", "recipient")
            },
        )
    return jsonify(
        schema_version=API_SCHEMA_VERSION,
        state=outcome.state,
        case_id=outcome.case_id,
        event_id=outcome.event_id,
    ), 202


def _page_args():
    try:
        limit = int(request.args.get("limit", 50))
        cursor = request.args.get("cursor")
        if limit < 1 or limit > 100 or (cursor is not None and int(cursor) < 0):
            raise ValueError
    except (TypeError, ValueError):
        return None
    return {
        "status": request.args.get("status") or None,
        "limit": limit,
        "cursor": cursor,
    }


def _page(read, community_id, safe):
    arguments = _page_args()
    if arguments is None:
        return _error("Invalid pagination", 400, ErrorCode.INVALID_PAGINATION)
    rows, next_cursor = read(community_id, **arguments)
    return jsonify(
        schema_version=API_SCHEMA_VERSION,
        items=[safe(row) for row in rows],
        next_cursor=str(next_cursor) if next_cursor is not None else None,
    )


def _safe_fields(*names):
    allowed = frozenset(names)
    return lambda row: {key: value for key, value in row.items() if key in allowed}


def _iso_dates(safe):
    """Serialize DATE as YYYY-MM-DD and TIMESTAMPTZ as ISO 8601 with an offset.

    Flask would write HTTP dates. Only the eight read lists use this; webhook
    and dashboard credential JSON keep their own formats (#1075).
    """

    def wire(value):
        if isinstance(value, datetime):
            # UTC keeps offsets whole: a session time zone can yield historic
            # offsets with seconds, which RFC 3339 date-time does not allow.
            aware = value if value.tzinfo else value.replace(tzinfo=UTC)
            return aware.astimezone(UTC).isoformat()
        if isinstance(value, date):
            return value.isoformat()
        return value

    def item(row):
        return {key: wire(value) for key, value in safe(row).items()}

    return item


_safe_formation = _iso_dates(
    _safe_fields(
        "case_id",
        "community_id",
        "adapter_key",
        "contract_version",
        "state",
        "next_action",
        "response_status",
        "retryable",
        "failure_code",
        "created_at",
        "delivered_at",
        "acknowledged_at",
    )
)

_safe_membership = _iso_dates(
    _safe_fields(
        "case_id",
        "mutation_id",
        "community_id",
        "mutation_type",
        "effective_date",
        "source_agreement_id",
        "state",
        "next_action",
        "response_status",
        "created_at",
        "updated_at",
    )
)

_safe_webhook_delivery = _safe_fields(
    "delivery_id",
    "status",
    "attempt_count",
    "response_status",
    "next_attempt_at",
    "last_attempt_at",
    "event_id",
    "event_type",
    "aggregate_id",
    "occurred_at",
)

_safe_job = _iso_dates(
    _safe_fields(
        "id",
        "territory",
        "started_at",
        "finished_at",
        "status",
        "attempts",
        "downloaded_files",
        "imported_files",
        "imported_readings",
        "error_code",
    )
)
_safe_delivery = _iso_dates(
    _safe_fields(
        "id",
        "contract_version",
        "format_version",
        "transport",
        "community_id",
        "period_start",
        "period_end",
        "status",
        "diagnostics",
        "record_count",
        "received_at",
    )
)
_safe_period = _iso_dates(
    _safe_fields(
        "id",
        "community_id",
        "period_start",
        "period_end",
        "total_production_kwh",
        "total_allocated_kwh",
        "total_surplus_kwh",
        "total_network_discount_chf",
        "status",
    )
)
_safe_invoice = _iso_dates(
    _safe_fields(
        "id", "invoice_number", "gross_chf", "issue_date", "due_date", "lifecycle_state"
    )
)
_safe_invoice_case = _iso_dates(
    _safe_fields("id", "invoice_id", "category", "status", "created_at", "updated_at")
)
_safe_payment = _iso_dates(
    _safe_fields(
        "id",
        "invoice_id",
        "entry_reference",
        "booking_date",
        "amount",
        "currency",
        "payment_reference",
        "is_reversal",
        "match_decision",
    )
)


@operator_api_bp.get("/api/operator/v1/communities/<community_id>/metering/jobs")
@require_operator("metering.read")
def metering_jobs(community_id):
    return _page(db.list_operator_metering_jobs, community_id, _safe_job)


@operator_api_bp.get(
    "/api/operator/v1/communities/<community_id>/metering/calculated-deliveries"
)
@require_operator("metering.read")
def calculated_deliveries(community_id):
    return _page(db.list_operator_calculated_deliveries, community_id, _safe_delivery)


@operator_api_bp.post(
    "/api/operator/v1/communities/<community_id>/metering/jobs/<int:job_id>/retry"
)
@require_operator("metering.mutate")
def retry_metering_job(community_id, job_id):
    key = _idempotency_key()
    if not key:
        return _error(
            "Valid Idempotency-Key required",
            400,
            ErrorCode.INVALID_IDEMPOTENCY_KEY,
            field="Idempotency-Key",
        )
    claim = db.claim_operator_ingestion_retry(community_id, job_id, key)
    if not claim:
        return _error("Resource not found or not eligible", 404)
    if claim.get("retry_after"):
        response = _error("Rate limit exceeded", 429)
        response.headers["Retry-After"] = str(claim["retry_after"])
        return response
    if claim.get("pending"):
        return _error("Retry already in progress", 409, ErrorCode.RETRY_IN_PROGRESS)
    if claim.get("replay"):
        return jsonify(schema_version=API_SCHEMA_VERSION, **claim["replay"])
    schedule = claim["schedule"]
    try:
        result = sdat_ingestion.run(
            schedule["territory"], {**schedule, "max_attempts": 1}
        )
    except Exception:
        db.release_operator_ingestion_retry(community_id, job_id, key)
        raise
    if result.get("status") == "locked":
        # Scheduled ingestion holds the territory: no attempt ran, so no cooldown.
        db.release_operator_ingestion_retry(community_id, job_id, key)
        return _error("Retry already in progress", 409, ErrorCode.RETRY_IN_PROGRESS)
    db.complete_operator_ingestion_retry(community_id, job_id, key, result)
    return jsonify(schema_version=API_SCHEMA_VERSION, **result)


@operator_api_bp.get("/api/operator/v1/communities/<community_id>/billing/periods")
@require_operator("billing.read")
def billing_periods(community_id):
    return _page(db.list_operator_billing_periods, community_id, _safe_period)


@operator_api_bp.get("/api/operator/v1/communities/<community_id>/billing/invoices")
@require_operator("billing.read")
def billing_invoices(community_id):
    return _page(db.list_operator_invoices, community_id, _safe_invoice)


@operator_api_bp.get("/api/operator/v1/communities/<community_id>/billing/cases")
@require_operator("cases.read")
def invoice_cases(community_id):
    return _page(db.list_operator_invoice_cases, community_id, _safe_invoice_case)


@operator_api_bp.get("/api/operator/v1/communities/<community_id>/payments/matches")
@require_operator("payments.read")
def payment_matches(community_id):
    return _page(db.list_operator_payment_matches, community_id, _safe_payment)


def _idempotency_key():
    value = request.headers.get("Idempotency-Key", "")
    return value if 1 <= len(value) <= 128 else None


@operator_api_bp.post(
    "/api/operator/v1/communities/<community_id>/billing/cases/<int:case_id>/responses"
)
@require_operator("cases.mutate")
def respond_invoice_case(community_id, case_id):
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return _error("JSON object required", 400)
    try:
        dry_run = operator_request.parse_dry_run(request.args, payload)
    except ValueError:
        return _error(
            "Invalid dry_run", 400, ErrorCode.INVALID_REQUEST, field="dry_run"
        )
    key = _idempotency_key()
    if not dry_run and not key:
        return _error(
            "Valid Idempotency-Key required",
            400,
            ErrorCode.INVALID_IDEMPOTENCY_KEY,
            field="Idempotency-Key",
        )
    # A wrong JSON type is a malformed request (400), like invoice_id for
    # payments; empty text or a disallowed transition stays a domain 409.
    for field in ("message", "status"):
        if not isinstance(payload.get(field, ""), str):
            return _error(
                "Invoice case update invalid", 400, ErrorCode.INVALID_CASE, field=field
            )
    try:
        result = db.respond_operator_invoice_case(
            case_id,
            community_id,
            g.operator_client["created_by"],
            payload.get("message", ""),
            payload.get("status", ""),
            key,
            **({"dry_run": True} if dry_run else {}),
        )
    except ValueError as exc:
        # Store validation messages stay internal; the API answer is fixed.
        return _error(
            "Invoice case update invalid",
            409,
            getattr(exc, "reason", ErrorCode.INVALID_CASE),
        )
    return (
        jsonify(schema_version=API_SCHEMA_VERSION, **result)
        if result
        else _error("Resource not found", 404)
    )


# Credits without a payment reference are booked only by a person in the workspace.
MISSING_REFERENCE_MESSAGE = (
    "Payment reference required. Only a person can assign a credit without one, "
    "in the billing workspace."
)


@operator_api_bp.post(
    "/api/operator/v1/communities/<community_id>/payments/matches/<int:entry_id>/confirm"
)
@require_operator("payments.mutate")
def confirm_payment_match(community_id, entry_id):
    key = _idempotency_key()
    if not key:
        return _error(
            "Valid Idempotency-Key required",
            400,
            ErrorCode.INVALID_IDEMPOTENCY_KEY,
            field="Idempotency-Key",
        )
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return _error("JSON object required", 400)
    try:
        dry_run = operator_request.parse_dry_run(request.args, payload)
    except ValueError:
        return _error("Invalid dry_run option", 400, ErrorCode.INVALID_REQUEST)
    invoice_id = payload.get("invoice_id")
    # bool is an int subclass; true must not confirm invoice 1.
    if not isinstance(invoice_id, int) or isinstance(invoice_id, bool):
        return _error(
            "Invalid payment confirmation",
            400,
            ErrorCode.INVALID_PAYMENT,
            field="invoice_id",
        )
    try:
        result = db.confirm_operator_payment_match(
            entry_id,
            payload["invoice_id"],
            community_id,
            g.operator_client["created_by"],
            key,
            **({"dry_run": True} if dry_run else {}),
        )
    except payment_reconciliation.BankPaymentDuplicate as exc:
        return _error(
            "Invalid payment confirmation",
            409,
            exc.reason,
            matching_entry_ids=[entry_id for entry_id, _ in exc.review],
        )
    except (TypeError, ValueError) as exc:
        # Store validation messages stay internal; the API answer is fixed.
        reason = getattr(exc, "reason", ErrorCode.INVALID_PAYMENT)
        return _error(
            MISSING_REFERENCE_MESSAGE
            if reason == ErrorCode.MISSING_REFERENCE
            else "Invalid payment confirmation",
            409,
            reason,
        )
    return (
        jsonify(schema_version=API_SCHEMA_VERSION, **result)
        if result
        else _error("Resource not found or not eligible", 404)
    )


def _is_confirmed_admin(member: dict | None) -> bool:
    return bool(
        member
        and community_access.is_administrator(member)
        and member.get("status") == "confirmed"
    )


def _admin_for(community_id: str, building_id: str | None) -> bool:
    status = formation_wizard.get_community_status(community_id, building_id)
    member = next(
        (
            row
            for row in (status or {}).get("members", [])
            if row["building_id"] == building_id
        ),
        None,
    )
    return _is_confirmed_admin(member)


def _creator_authority(community_id: str, building_id: str | None) -> bool | None:
    """Return a credential creator's current authority, or None when unknown."""
    try:
        return db.operator_creator_is_confirmed_admin(community_id, building_id)
    except Exception:
        logger.exception("[OPERATOR] Creator authority lookup failed")
        return None


def _require_csrf():
    submitted = request.headers.get("X-CSRF-Token") or request.form.get(
        "csrf_token", ""
    )
    expected = session.get("dashboard_csrf_token", "")
    return bool(
        isinstance(submitted, str)
        and isinstance(expected, str)
        and expected
        and hmac.compare_digest(submitted.encode(), expected.encode())
    )


def _safe_credential(row):
    allowed = {
        "id",
        "community_id",
        "name",
        "capabilities",
        "rate_limit_per_hour",
        "active",
        "created_at",
        "updated_at",
        "last_used_at",
        "webhook_url",
        "actor_kind",
        "agent_label",
    }
    return {
        **{key: value for key, value in row.items() if key in allowed},
        "webhook_requires_rotation": bool(
            row.get("webhook_url") and not row.get("webhook_secret")
        ),
    }


@operator_api_bp.post("/leg/community/<community_id>/operator-api/credentials")
def create_credential(community_id):
    building_id = session.get("dashboard_building_id")
    if not _admin_for(community_id, building_id):
        return _error("Forbidden", 403)
    if not _require_csrf():
        return _error("Invalid CSRF token", 400)
    if request.is_json:
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return _error("JSON body must be an object", 400)
        raw_capabilities = payload.get("capabilities")
        if not isinstance(raw_capabilities, list):
            return _error("Capabilities must be a list", 400)
    else:
        payload = request.form
        raw_capabilities = payload.getlist("capabilities")
    if not all(isinstance(item, str) for item in raw_capabilities):
        return _error("Invalid capabilities", 400)
    capabilities = sorted(set(raw_capabilities))
    if not capabilities or not set(capabilities) <= CAPABILITIES:
        return _error("Invalid capabilities", 400)
    actor_kind = payload.get("actor_kind")
    agent_label = payload.get("agent_label")
    if actor_kind not in ("human", "service", "agent"):
        return _error("Actor kind is required", 400)
    if agent_label is not None and (
        not isinstance(agent_label, str) or len(agent_label) > 200
    ):
        return _error("Invalid agent label", 400)
    agent_label = (agent_label or "").strip() or None
    name = str(payload.get("name", "")).strip()
    webhook_url = str(payload.get("webhook_url", "")).strip() or None
    if not name:
        return _error("Credential name is required", 400)
    if webhook_url:
        parsed = urlparse(webhook_url)
        if parsed.scheme != "https" or not parsed.hostname:
            return _error("Webhook URL must use HTTPS", 400)
        if not _is_public_webhook_url(webhook_url):
            return _error("Webhook host must be publicly routable", 400)
    token = _new_secret("olk_")
    token_hash = _token_hash(token)
    try:
        row = db.create_operator_api_client(
            community_id,
            building_id,
            name,
            capabilities,
            token_hash,
            webhook_url,
            actor_kind=actor_kind,
            agent_label=agent_label,
        )
    except db.OperatorCredentialLimitReached:
        return _error("Credential limit reached", 409)
    webhook_secret = row["webhook_secret"]
    return jsonify(
        credential=_safe_credential(row),
        token=token,
        webhook_secret=webhook_secret,
    ), 201


@operator_api_bp.get("/leg/community/<community_id>/operator-api/credentials")
def list_credentials(community_id):
    if not _admin_for(community_id, session.get("dashboard_building_id")):
        return _error("Forbidden", 403)
    if request.accept_mimetypes.best == "text/html":
        from i18n import gettext as _

        session.setdefault("dashboard_csrf_token", secrets.token_urlsafe(32))
        return render_template(
            "operator_credentials.html",
            community=community_id,
            credentials=[
                _safe_credential(r) for r in db.list_operator_api_clients(community_id)
            ],
            grants=db.list_oauth_grants(community_id),
            csrf=session["dashboard_csrf_token"],
            _=_,
            private_page=True,
        )
    if not _require_csrf():
        return _error("Invalid CSRF token", 400)
    return jsonify(
        credentials=[
            _safe_credential(row) for row in db.list_operator_api_clients(community_id)
        ]
    )


@operator_api_bp.post(
    "/leg/community/<community_id>/operator-api/credentials/<client_id>/rotate"
)
def rotate_credential(community_id, client_id):
    if not _admin_for(community_id, session.get("dashboard_building_id")):
        return _error("Forbidden", 403)
    if not _require_csrf():
        return _error("Invalid CSRF token", 400)
    credential = next(
        (
            row
            for row in db.list_operator_api_clients(community_id)
            if row["id"] == client_id
        ),
        None,
    )
    if not credential:
        return _error("Credential not found", 404)
    if credential["created_by"] != session.get("dashboard_building_id"):
        return _error("Forbidden", 403)
    token = _new_secret("olk_")
    token_hash = _token_hash(token)
    try:
        row = db.rotate_operator_api_client(community_id, client_id, token_hash)
    except db.OperatorCredentialLimitReached:
        return _error("Credential limit reached", 409)
    return (
        jsonify(
            credential=_safe_credential(row),
            token=token,
            webhook_secret=row["webhook_secret"],
        )
        if row
        else _error("Credential not found", 404)
    )


@operator_api_bp.post(
    "/leg/community/<community_id>/operator-api/credentials/<client_id>/revoke"
)
def revoke_credential(community_id, client_id):
    if not _require_csrf():
        return _error("Invalid CSRF token", 400)
    if not _admin_for(community_id, session.get("dashboard_building_id")):
        return _error("Forbidden", 403)
    row = db.revoke_operator_api_client(community_id, client_id)
    return (
        jsonify(credential=_safe_credential(row))
        if row
        else _error("Credential not found", 404)
    )


@operator_api_bp.get("/leg/community/<community_id>/operator-api/deliveries")
def list_webhook_deliveries(community_id):
    if not _admin_for(community_id, session.get("dashboard_building_id")):
        return _error("Forbidden", 403)
    return jsonify(
        deliveries=[
            _safe_webhook_delivery(row)
            for row in db.list_operator_webhook_deliveries(community_id)
        ]
    )


@operator_api_bp.post(
    "/leg/community/<community_id>/operator-api/deliveries/<delivery_id>/retry"
)
def retry_webhook_delivery(community_id, delivery_id):
    if not _admin_for(community_id, session.get("dashboard_building_id")):
        return _error("Forbidden", 403)
    if not _require_csrf():
        return _error("Invalid CSRF token", 400)
    delivery = db.retry_operator_webhook_delivery(community_id, delivery_id)
    return jsonify(delivery=delivery) if delivery else _error("Delivery not found", 404)


def _is_public_webhook_address(value):
    """Check embedded destinations before the interpreter's general IP policy."""
    address = ip_address(value)
    if address.version == 6:
        if address.teredo is not None:
            return all(ipv4.is_global for ipv4 in address.teredo)
        if address.sixtofour is not None:
            return address.sixtofour.is_global
        # Python 3.12.3 reports ::ffff:100.64.0.1 as global.
        if address.ipv4_mapped is not None:
            return address.ipv4_mapped.is_global
        if address.is_site_local:
            return False
        if address in ip_network("::/96") or address in ip_network("64:ff9b::/96"):
            return IPv4Address(int(address) & 0xFFFFFFFF).is_global
        # Local-use NAT64 hides a translation prefix length that the address
        # does not reveal. Older 3.11 patch releases report it as global.
        if address in ip_network("64:ff9b:1::/48"):
            return False
    return address.is_global


def _public_webhook_addresses(url):
    parsed = urlparse(url)
    if parsed.scheme != "https" or not parsed.hostname:
        return ()
    try:
        addresses = {
            item[4][0]
            for item in socket.getaddrinfo(
                parsed.hostname, 443, type=socket.SOCK_STREAM
            )
        }
    except socket.gaierror:
        return ()
    return (
        tuple(sorted(addresses))
        if addresses and all(_is_public_webhook_address(value) for value in addresses)
        else ()
    )


def _is_public_webhook_url(url):
    """Validate a public destination or the confined worker's exact local sink."""
    if current_app.config.get("SANDBOX_SIMULATION"):
        return (
            os.environ.get("OPENLEG_SANDBOX_WORKER") == "1"
            and url == SANDBOX_WEBHOOK_URL
        )
    return bool(_public_webhook_addresses(url))


def _default_transport(url, body, headers, timeout):
    deadline = time.monotonic() + timeout
    parsed = urlparse(url)
    addresses = _public_webhook_addresses(url)
    if not addresses:
        raise ValueError("Webhook destination is not public")
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("Webhook delivery deadline exceeded")
    connection = _PinnedHTTPSConnection(
        parsed.hostname, addresses[0], parsed.port or 443, timeout=remaining
    )
    try:
        target = parsed.path or "/"
        if parsed.query:
            target += "?" + parsed.query
        connection.request("POST", target, body=body, headers=headers)
        with connection.getresponse() as response:
            return response.status
    finally:
        connection.close()


class _DeadlineReader(io.RawIOBase):
    """Refresh the socket timeout before every raw read, including header reads."""

    def __init__(self, connection):
        self.connection = connection

    def readable(self):
        return True

    def readinto(self, buffer):
        self.connection.sock.settimeout(self.connection.remaining())
        return self.connection.sock.recv_into(buffer)


class _DeadlineSocket:
    """HTTP socket facade sharing the connect/TLS deadline with writes and reads."""

    def __init__(self, sock, remaining):
        self.sock = sock
        self.remaining = remaining

    def sendall(self, data):
        self.sock.settimeout(self.remaining())
        self.sock.sendall(data)

    def makefile(self, mode):
        return io.BufferedReader(_DeadlineReader(self))

    def close(self):
        self.sock.close()


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """Connect to a validated address while verifying TLS for the original host."""

    def __init__(self, hostname, address, port, *, timeout):
        self._deadline = time.monotonic() + timeout
        super().__init__(
            hostname, port=port, timeout=timeout, context=ssl.create_default_context()
        )
        self._validated_address = address

    def _remaining(self):
        remaining = self._deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Webhook delivery deadline exceeded")
        return remaining

    def connect(self):
        raw = socket.create_connection(
            (self._validated_address, self.port), self._remaining(), self.source_address
        )
        try:
            raw.settimeout(self._remaining())
            secured = self._context.wrap_socket(raw, server_hostname=self.host)
        except BaseException:
            raw.close()
            raise
        self.sock = _DeadlineSocket(secured, self._remaining)


def dispatch_pending_webhooks(
    *,
    transport=None,
    max_attempts=5,
    batch_size=50,
    signing_key=None,
    community_id=None,
    clock=None,
):
    """Claim scoped deliveries, sign payloads and record retryable transport results."""
    clock = clock or time.monotonic
    run_deadline = clock() + 120
    transport = transport or _default_transport
    batch_size = max(1, min(int(batch_size), MAX_WEBHOOK_BATCH_SIZE))
    totals = {"attempted": 0, "delivered": 0, "failed": 0}
    claim = {"max_attempts": max_attempts, "limit": batch_size}
    if community_id is not None:
        claim["community_id"] = community_id
    timed_out_clients = set()
    for row in db.get_pending_webhook_deliveries(**claim):
        if clock() >= run_deadline or row["client_id"] in timed_out_clients:
            db.release_webhook_delivery(row["delivery_id"], claim_id=row["claim_id"])
            continue
        totals["attempted"] += 1
        # Recheck per delivery: authority can be lost during a run.
        authority = _creator_authority(row["community_id"], row.get("created_by"))
        if authority is None:
            # Storage is unavailable; this is transient, not a loss of
            # authority, so keep the delivery within its retry budget.
            retryable = row["attempt_count"] + 1 < max_attempts
            db.record_webhook_attempt(
                row["delivery_id"],
                claim_id=row["claim_id"],
                status="retry" if retryable else "failed",
                response_status=0,
                retryable=retryable,
            )
            totals["failed"] += 1
            continue
        if (
            not authority
            or row.get("status") != "processing"
            or row.get("schema_version") != EVENT_SCHEMA_VERSION
            or not row.get("webhook_secret")
        ):
            db.record_webhook_attempt(
                row["delivery_id"],
                claim_id=row["claim_id"],
                status="failed",
                response_status=0,
                retryable=False,
            )
            totals["failed"] += 1
            continue
        payload = {
            key: row[key]
            for key in (
                "event_id",
                "event_type",
                "schema_version",
                "aggregate_id",
                "community_id",
                "payload",
                "occurred_at",
            )
        }
        if row.get("actor"):
            payload["actor"] = row["actor"]
        payload["delivery_id"] = row["delivery_id"]
        payload["sent_at"] = datetime.now(UTC).isoformat()
        body = json.dumps(
            payload, sort_keys=True, separators=(",", ":"), default=_json_default
        ).encode()
        headers = {
            "Content-Type": "application/json",
            "OpenLEG-Delivery": row["delivery_id"],
            "OpenLEG-Signature": sign_webhook(
                body,
                row["webhook_secret"],
            ),
        }
        # Release outside the transport handler: a release failure is not a
        # failed delivery and must not consume an attempt.
        remaining = run_deadline - clock()
        if remaining <= 0:
            db.release_webhook_delivery(row["delivery_id"], claim_id=row["claim_id"])
            totals["attempted"] -= 1
            continue
        try:
            status = transport(row["webhook_url"], body, headers, min(15, remaining))
        except TimeoutError:
            timed_out_clients.add(row["client_id"])
            status = 0
        except urllib.error.HTTPError as error:
            status = error.code
        except Exception:
            status = 0
        delivered = 200 <= status < 300
        retryable = not delivered and row["attempt_count"] + 1 < max_attempts
        state = "delivered" if delivered else ("retry" if retryable else "failed")
        db.record_webhook_attempt(
            row["delivery_id"],
            claim_id=row["claim_id"],
            status=state,
            response_status=status,
            retryable=retryable,
        )
        totals["delivered" if delivered else "failed"] += 1
    return totals


@operator_api_bp.post(
    "/leg/community/<community_id>/operator-api/credentials/grants/<grant_id>/revoke"
)
def revoke_oauth_grant(community_id, grant_id):
    if not _admin_for(community_id, session.get("dashboard_building_id")):
        return _error("Forbidden", 403)
    if not _require_csrf():
        return _error("Invalid CSRF token", 400)
    if not db.revoke_oauth_grant(community_id, grant_id):
        return _error("Grant not found", 404)
    return redirect(url_for("operator_api.list_credentials", community_id=community_id))


@operator_api_bp.route(
    "/leg/community/<community_id>/operator-api/confirmations/<request_id>",
    methods=["GET", "POST"],
)
@_retryable_submission_errors
def agent_confirmation_page(community_id, request_id):
    from flask import redirect, render_template, url_for

    import agent_confirmation

    building_id = session.get("dashboard_building_id")
    if not building_id:
        # Signed out: the same answer whether or not the request exists.
        if request.method == "GET":
            return render_template("agent_confirmation_signin.html"), 403
        return _error("Confirmation denied", 403)
    row, denied = _confirmation_gate(community_id, request_id, building_id)
    if denied:
        return denied
    if request.method == "GET":
        return render_template(
            "agent_confirmation.html",
            pending=row,
            csrf_token=session.get("dashboard_csrf_token", ""),
        )
    if not _require_csrf():
        return _error("Confirmation denied", 403)
    try:
        result = agent_confirmation.confirm(community_id, request_id, building_id)
    except LookupError:
        return _error("Not found", 404)
    except PermissionError:
        return _error("Confirmation denied", 403)
    except (
        db.VnbSubmissionConflict,
        vnb_exchange.FormationSubmissionInvalid,
        vnb_exchange.ParticipantMutationInvalid,
        ValueError,
    ):
        return _error("Confirmation changed; preview again", 409)
    except db.VnbExchangeStoreError:
        return _error("Confirmation unavailable", 503)
    if request.form:
        # The page shows whatever settled the request, also when a rejection
        # or the deadline came first. Build the location from the stored
        # request, not the request URL.
        return redirect(
            url_for(
                "operator_api.agent_confirmation_page",
                community_id=row["community_id"],
                request_id=row["request_id"],
            ),
            code=303,
        )
    return jsonify(schema_version=API_SCHEMA_VERSION, **result), (
        409 if result["state"] in ("expired", "rejected") else 200
    )


def _confirmation_gate(community_id, request_id, building_id):
    """Return the request for a signed-in confirmed admin, or the denial."""
    row = db.get_agent_confirmation_request(community_id, request_id)
    if not row:
        return None, _error("Not found", 404)
    # The viewer's own row only, whatever their neighbour-sharing consent.
    member = db.fetch_community_viewer_membership(community_id, building_id)
    if not member or member.get("status") != "confirmed":
        # Invited, rejected and departed households are outside the LEG here,
        # as on the dashboard: they learn nothing about its requests.
        return None, _error("Not found", 404)
    if not _is_confirmed_admin(member):
        return None, _error("Confirmation denied", 403)
    return row, None


@operator_api_bp.post(
    "/leg/community/<community_id>/operator-api/confirmations/<request_id>/reject"
)
@_retryable_submission_errors
def reject_agent_request(community_id, request_id):
    """Let an administrator turn down a pending agent request (#1065)."""
    building_id = session.get("dashboard_building_id")
    if not building_id:
        return _error("Confirmation denied", 403)
    row, denied = _confirmation_gate(community_id, request_id, building_id)
    if denied:
        return denied
    if not _require_csrf():
        return _error("Confirmation denied", 403)
    try:
        result = db.reject_agent_confirmation_request(
            community_id, request_id, building_id
        )
    except LookupError:
        return _error("Not found", 404)
    except PermissionError:
        return _error("Confirmation denied", 403)
    if request.form:
        # As for confirmation: the page shows a confirmation or expiry too.
        return redirect(
            url_for(
                "operator_api.agent_confirmation_page",
                community_id=row["community_id"],
                request_id=row["request_id"],
            ),
            code=303,
        )
    return jsonify(schema_version=API_SCHEMA_VERSION, **result), (
        200 if result["state"] == "rejected" else 409
    )
