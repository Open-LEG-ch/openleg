# SPDX-License-Identifier: AGPL-3.0-or-later
"""Owner sessions manage telemetry; installation credentials can only ingest."""

import hmac
import json

from flask import Blueprint, g, jsonify, request, session

import telemetry_audit
from security_extensions import limiter
from store import telemetry as store
from telemetry import MAX_BYTES, TelemetryError, integer

telemetry_bp = Blueprint(
    "telemetry",
    __name__,
    url_prefix="/api/telemetry/v1/communities/<community>/installations",
)

_READ_ACTIONS = {
    "installations": "list_installations",
    "samples": "read_samples",
    "export": "export",
    "aggregates": "read_aggregates",
    "summary": "read_summary",
    "notices": "read_notices",
}
_OWNER_ACTIONS = {"delete", "revoke", "rotate", "share", "unshare", "retention"}


@telemetry_bp.after_request
def _audit(response):
    if not getattr(g, "telemetry_started", False):
        return response
    endpoint = request.endpoint.rsplit(".", 1)[-1]
    params = request.view_args
    installation = params.get("installation")
    if request.method in ("GET", "HEAD"):
        action = _READ_ACTIONS[endpoint]
    elif endpoint == "change":
        action = params["action"]
        if action not in _OWNER_ACTIONS:
            action = "change"
    else:
        action = {
            "installations": "enroll",
            "samples": "ingest",
            "delete": "delete",
            "acknowledge_notice": "acknowledge_notice",
        }[endpoint]
    return telemetry_audit.log_decision(
        response,
        action=action,
        actor=installation
        if action == "ingest"
        else session.get("dashboard_building_id"),
        community_scoped=True,
        installation=installation or getattr(g, "telemetry_enrolled_id", None),
    )


@telemetry_bp.errorhandler(TelemetryError)
def _error(exc):
    g.telemetry_denial_reason = exc.code
    if exc.community_id is not None:
        g.telemetry_verified_community = exc.community_id
    response = jsonify({"error": exc.code})
    response.status_code = exc.status
    if exc.status == 429:
        response.headers["Retry-After"] = "60"
    return response


def _actor(*, mutation=False):
    g.telemetry_started = True
    actor = session.get("dashboard_building_id")
    if not actor:
        raise TelemetryError("session_required", 401)
    if mutation:
        token = request.headers.get("X-CSRF-Token", "")
        expected = session.get("dashboard_csrf_token", "")
        if (
            not token
            or not expected
            or not hmac.compare_digest(token.encode(), expected.encode())
        ):
            raise TelemetryError("csrf_failed", 403)
    return actor


def _payload():
    if request.mimetype != "application/json":
        raise TelemetryError("json_required", 415)
    if request.content_encoding or (request.content_length or 0) > MAX_BYTES:
        raise TelemetryError("payload_too_large", 413)
    raw = request.stream.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise TelemetryError("payload_too_large", 413)
    try:
        return json.loads(raw)
    except (ValueError, UnicodeError, RecursionError):
        raise TelemetryError() from None


def _scoped_json(result, community):
    g.telemetry_verified_community = community
    return jsonify(result)


@telemetry_bp.route("", methods=["POST", "GET"])
def installations(community):
    actor = _actor(mutation=request.method == "POST")
    if request.method == "POST":
        enrolled = store.enroll(community, actor, _payload())
        g.telemetry_enrolled_id = enrolled["installation"]["id"]
        return _scoped_json(enrolled, community), 201
    return _scoped_json(
        {"installations": store.list_installations(community, actor)}, community
    )


@telemetry_bp.route("/<uuid:installation>/samples", methods=["POST", "GET"])
@limiter.limit("120 per minute", methods=["POST"])
def samples(community, installation):
    installation = str(installation)
    if request.method in ("GET", "HEAD"):
        return _read(community, installation)
    g.telemetry_started = True
    authorization = request.headers.get("Authorization", "")
    token = authorization[7:] if authorization.startswith("Bearer ") else ""
    store.charge_ingestion(community, installation, token)
    g.telemetry_verified_community = community
    result, g.telemetry_sample_ingest = store.ingest(
        community, installation, token, _payload()
    )
    return jsonify(result), 201


def _read(community, installation):
    g.telemetry_started = True
    try:
        after = integer(int(request.args.get("after", "0")), 0, 2**63 - 1)
    except ValueError:
        raise TelemetryError() from None
    return _scoped_json(
        store.read(community, str(installation), _actor(), after=after), community
    )


@telemetry_bp.get("/<uuid:installation>/export")
def export(community, installation):
    return _read(community, installation)


@telemetry_bp.get("/<uuid:installation>/aggregates")
def aggregates(community, installation):
    return _scoped_json(
        store.read(community, str(installation), _actor(), aggregates=True), community
    )


@telemetry_bp.get("/summary")
def summary(community):
    return _scoped_json(store.shared_overview(community, _actor()), community)


@telemetry_bp.get("/<uuid:installation>/notices")
def notices(community, installation):
    return _scoped_json(
        store.owner_notices(community, str(installation), _actor()), community
    )


@telemetry_bp.post("/<uuid:installation>/notices/<uuid:notice_id>/acknowledge")
def acknowledge_notice(community, installation, notice_id):
    return _scoped_json(
        store.acknowledge_notice(
            community,
            str(installation),
            _actor(mutation=True),
            str(notice_id),
            _payload(),
        ),
        community,
    )


@telemetry_bp.delete("/<uuid:installation>")
def delete(community, installation):
    return _scoped_json(
        store.change(community, str(installation), _actor(mutation=True), "delete"),
        community,
    )


@telemetry_bp.post("/<uuid:installation>/<action>")
def change(community, installation, action):
    actor = _actor(mutation=True)
    payload = _payload() if action in ("share", "unshare", "retention") else None
    return _scoped_json(
        store.change(community, str(installation), actor, action, payload), community
    )
