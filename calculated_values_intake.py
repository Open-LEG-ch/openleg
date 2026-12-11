# SPDX-License-Identifier: AGPL-3.0-or-later
"""Receive VNB calculated values for one authenticated territory.

The admin routes and the scoped utility intake routes both call these
handlers, so every caller runs the same payload, sender and metering-point
checks. The caller authenticates first and passes the territory taken from the
request path; a payload cannot choose another territory.
"""

import json
import logging
import re
from decimal import Decimal, InvalidOperation
from math import isfinite

import psycopg2
from flask import jsonify, request

import database as db
import e66_evidence
import sdat_eic
import vnb_calculated_values

logger = logging.getLogger(__name__)

TERRITORY_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")

E66_ERROR_CODES = {
    "invalid_e66": "invalid_e66",
    "ambiguous_e66_identity": "ambiguous_e66_identity",
    "e66_function_requires_operator_review": "e66_function_requires_operator_review",
    "missing_e66_provenance": "missing_e66_provenance",
    "invalid_e66_period": "invalid_e66_period",
    "incomplete_e66_channels": "incomplete_e66_channels",
    "duplicate_e66_channel": "duplicate_e66_channel",
    "incomplete_e66_period": "incomplete_e66_period",
    "ambiguous_e66_observation": "ambiguous_e66_observation",
    "unsupported_e66_quality": "unsupported_e66_quality",
    "invalid_e66_precision": "invalid_e66_precision",
    "e66_value_out_of_range": "e66_value_out_of_range",
    "unbalanced_e66_channels": "unbalanced_e66_channels",
    "e66_mapping_unavailable": "e66_mapping_unavailable",
    "ambiguous_e66_community": "ambiguous_e66_community",
    "e66_mapping_outside_validity": "e66_mapping_outside_validity",
    "e66_mapping_direction_mismatch": "e66_mapping_direction_mismatch",
    "e66_document_identity_conflict": "e66_document_identity_conflict",
    "e66_replacement_requires_withdrawal": "e66_replacement_requires_withdrawal",
}


def _exact_number(text):
    """Decode a JSON number exactly, or None when Decimal cannot hold it.

    None fails quantity validation, so an exponent beyond Decimal's range is a
    rejected delivery instead of a server error or a value rounded to 0.
    """
    try:
        return Decimal(text)
    except InvalidOperation:
        return None


def receive_json(territory, *, default_transport=None):
    """Validate and store a JSON delivery for the path territory.

    Without ``default_transport`` the payload must name its transport.
    """
    if not TERRITORY_RE.fullmatch(territory):
        return jsonify({"error": "invalid_territory"}), 400
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"error": "invalid_payload"}), 400
    delivery = payload.get("delivery")
    if not isinstance(delivery, dict):
        return jsonify({"error": "invalid_delivery"}), 400
    if isinstance(delivery.get("records"), list):
        # Decode original quantity digits for validation. Other fields retain
        # their existing JSON types so Decimal cannot enter persisted metadata.
        exact_payload = json.loads(
            request.get_data(cache=True), parse_float=_exact_number
        )
        for record, exact_record in zip(
            delivery["records"], exact_payload["delivery"]["records"]
        ):
            if isinstance(record, dict) and "value" in record:
                exact = exact_record["value"]
                # Keep overflowed JSON numbers non-finite so validation refuses them.
                if not isinstance(exact, Decimal) or isfinite(float(exact)):
                    record["value"] = exact
    # The path is the authenticated tenant scope; clients cannot select another.
    delivery["territory"] = territory
    transport = payload.get("transport", default_transport)
    try:
        result = vnb_calculated_values.accept_delivery(
            delivery,
            transport=transport,
            evidence=request.get_data(cache=True),
        )
    except psycopg2.Error as error:
        # Database error text can quote submitted values; log only its type.
        logger.error(
            "[CALCULATED_VALUES] delivery not stored: %s", type(error).__name__
        )
        return jsonify({"error": "calculated_values_unavailable"}), 503
    return jsonify(result), 201 if result["status"] == "accepted" else 422


def receive_e66(territory):
    """Validate and store a raw E66 document for the path territory."""
    if not TERRITORY_RE.fullmatch(territory):
        return jsonify(error="invalid_territory"), 400
    if request.mimetype not in {"application/xml", "text/xml"}:
        return jsonify(error="e66_xml_required"), 415
    evidence = request.get_data(cache=True)
    try:
        document = e66_evidence.parse_source(evidence)
        result = db.ingest_e66_calculated_values(territory, document, evidence)
    except e66_evidence.E66EvidenceError as error:
        return jsonify(error=E66_ERROR_CODES.get(str(error), "invalid_e66")), 422
    except psycopg2.Error:
        return jsonify(error="calculated_values_unavailable"), 503
    if result["status"] in sdat_eic.NON_RETRYABLE:
        return jsonify(**result, message=sdat_eic.message(result["error"])), 422
    if result["status"] != "accepted":
        return jsonify(result), 422
    return jsonify(result), 200 if result.get("replayed") else 201
