# SPDX-License-Identifier: AGPL-3.0-or-later
"""Metering intake for a Netzbetreiber with a territory-scoped credential.

A token has the form ``olui_<key id>_<secret>``. The key ID is public and
selects the stored credential; only a SHA-256 digest of the secret is stored.
Clients send ``Authorization: Bearer <token>``. A credential works for one
territory and only for the intake capabilities it names. It grants no session,
no read access and no admin action.
"""

import hashlib
import hmac
import logging
import re
import secrets
from functools import partial

import psycopg2
from flask import Blueprint, jsonify, request
from werkzeug.exceptions import BadRequest, RequestEntityTooLarge

import calculated_values_intake
import database as db
from security_extensions import limiter

logger = logging.getLogger(__name__)

TOKEN_PREFIX = "olui_"
CAPABILITY_E66 = "metering:e66"
CAPABILITY_CALCULATED_VALUES = "metering:calculated_values"
RATE_LIMIT = "120 per minute"
_TOKEN_RE = re.compile(r"^olui_([0-9a-f]{16})_([A-Za-z0-9_-]{43})$")
_REALM = 'Bearer realm="openleg-utility-intake"'

utility_intake_bp = Blueprint("utility_intake", __name__)


def secret_hash(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


def new_token() -> tuple[str, str, str]:
    """Return a fresh token, its public key ID and the secret digest to store."""
    key_id = secrets.token_hex(8)
    secret = secrets.token_urlsafe(32)
    return f"{TOKEN_PREFIX}{key_id}_{secret}", key_id, secret_hash(secret)


def parse_token(token: str) -> tuple[str, str] | None:
    match = _TOKEN_RE.fullmatch(token)
    return (match[1], match[2]) if match else None


def public_credential(row: dict) -> dict:
    """Return the fields a client or admin may see; never the secret digest."""
    return {
        "key_id": row["key_id"],
        "client_id": row["client_id"],
        "territory": row["territory"],
        "capabilities": list(row["capabilities"]),
        "created_at": row["created_at"].isoformat() if row["created_at"] else None,
        "created_by": row["created_by"],
        "rotated_from": row.get("rotated_from"),
        "revoked_at": row["revoked_at"].isoformat() if row["revoked_at"] else None,
        "last_used_at": (
            row["last_used_at"].isoformat() if row["last_used_at"] else None
        ),
        "active": row["revoked_at"] is None,
    }


def _denied(status, error, *, challenge=None):
    response = jsonify(error=error)
    response.status_code = status
    if status == 401:
        response.headers["WWW-Authenticate"] = challenge or _REALM
    return response


def _authenticate():
    """Return (credential, None) or (None, error response)."""
    # RFC 9110: the auth scheme is case-insensitive; the token is not.
    scheme, _, token = request.headers.get("Authorization", "").partition(" ")
    if scheme.lower() != "bearer":
        return None, _denied(401, "authentication_required")
    parsed = parse_token(token.strip())
    invalid = _denied(
        401, "invalid_credential", challenge=_REALM + ', error="invalid_token"'
    )
    if parsed is None:
        logger.warning("[UTILITY_INTAKE] malformed bearer token")
        return None, invalid
    key_id, secret = parsed
    credential = db.get_utility_intake_credential(key_id)
    if credential is None or not hmac.compare_digest(
        credential["secret_hash"].encode("ascii"),
        secret_hash(secret).encode("ascii"),
    ):
        logger.warning("[UTILITY_INTAKE] unknown credential key_id=%s", key_id)
        return None, invalid
    if credential["revoked_at"] is not None:
        logger.warning("[UTILITY_INTAKE] revoked credential key_id=%s", key_id)
        return None, invalid
    return credential, None


def _evidence_digest():
    """Return (body SHA-256, None), or (None, error) if the body is unreadable.

    The error is too large (413) or a client disconnect while reading (400).
    """
    try:
        return hashlib.sha256(request.get_data(cache=True)).hexdigest(), None
    except (RequestEntityTooLarge, BadRequest) as error:
        return None, error


def _record(credential, capability, event, status, digest):
    db.record_utility_intake(credential, capability, event, status, digest)
    logger.info(
        "[UTILITY_INTAKE] key_id=%s client_id=%s territory=%s capability=%s "
        "event=%s status=%s",
        credential["key_id"],
        credential["client_id"],
        credential["territory"],
        capability,
        event,
        status,
    )


def _audit_failed(credential, error):
    # Database error text can quote row values; log only its type.
    logger.error(
        "[UTILITY_INTAKE] audit write failed key_id=%s error=%s",
        credential["key_id"],
        type(error).__name__,
    )


def _record_after(credential, capability, event, status, digest):
    """Append an audit row once the response is decided; never fail the request."""
    try:
        _record(credential, capability, event, status, digest)
    except psycopg2.Error as error:
        _audit_failed(credential, error)


def _intake(territory, capability, receive):
    try:
        credential, error = _authenticate()
    except psycopg2.Error:
        return _denied(503, "calculated_values_unavailable")
    if error is not None:
        return error
    digest, body_error = _evidence_digest()
    if territory != credential["territory"]:
        _record_after(credential, capability, "refused", 403, digest)
        return _denied(403, "territory_denied")
    if capability not in credential["capabilities"]:
        _record_after(credential, capability, "refused", 403, digest)
        return _denied(403, "capability_denied")
    if body_error is not None:
        _record_after(credential, capability, "refused", body_error.code, None)
        raise body_error
    # Fail closed: a delivery is processed only after its receipt is durable.
    try:
        _record(credential, capability, "received", None, digest)
    except psycopg2.Error as error:
        _audit_failed(credential, error)
        return _denied(503, "calculated_values_unavailable")
    try:
        response, status = receive(territory)
    except Exception:
        _record_after(credential, capability, "completed", 500, digest)
        raise
    _record_after(credential, capability, "completed", status, digest)
    return response, status


def _rate_limited(capability, _limit):
    """Audit a rate-limited request that carries a valid credential.

    Returning nothing keeps the limiter's own 429 response. The body is not
    read, so a refused request costs no upload and its digest stays empty.
    """
    try:
        credential, error = _authenticate()
    except psycopg2.Error:
        return
    if error is None:
        _record_after(credential, capability, "refused", 429, None)


@utility_intake_bp.after_request
def private_intake_headers(response):
    response.headers.update(
        {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}
    )
    return response


@utility_intake_bp.post("/api/utility/v1/territories/<territory>/e66")
@limiter.limit(RATE_LIMIT, on_breach=partial(_rate_limited, CAPABILITY_E66))
def e66(territory):
    return _intake(territory, CAPABILITY_E66, calculated_values_intake.receive_e66)


@utility_intake_bp.post("/api/utility/v1/territories/<territory>/calculated-values")
@limiter.limit(
    RATE_LIMIT, on_breach=partial(_rate_limited, CAPABILITY_CALCULATED_VALUES)
)
def calculated_values(territory):
    return _intake(
        territory,
        CAPABILITY_CALCULATED_VALUES,
        calculated_values_intake.receive_json,
    )
