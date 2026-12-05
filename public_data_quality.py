# SPDX-License-Identifier: AGPL-3.0-or-later
"""Plausibility rules and quarantine for parsed public deliveries."""

import hashlib
import json
import logging
import os
from math import isfinite

from flask import current_app, has_app_context

import database as db
import email_utils
from app_config import DEFAULT_ADMIN_EMAIL
from i18n import gettext as _

logger = logging.getLogger(__name__)

LIMITS = {
    "ELCOM_CHANGE_PCT": 40,
    "ELCOM_COMPONENT_MIN_RP_KWH": 10,
    "ELCOM_DROP_PCT": 30,
    "REPORTER_SHARE_POINTS": 15,
    "REPORTER_CHANGE_PCT": 50,
    "REPORTER_DROP_PCT": 10,
    "SONNENDACH_CHANGE_PCT": 25,
    "SONNENDACH_DROP_PCT": 10,
    "FORECAST_MAX_W_M2": 1500,
    "FORECAST_MIN_HOURS": 18,
    "FORECAST_INCOMPLETE_PCT": 10,
}

# Each metric has an absolute tolerance, and optionally a relative tolerance.
ELCOM_FIELDS = {
    "total_rp_kwh": (2, "ELCOM_CHANGE_PCT"),
    "energy_rp_kwh": ("ELCOM_COMPONENT_MIN_RP_KWH", "ELCOM_CHANGE_PCT"),
    "grid_rp_kwh": ("ELCOM_COMPONENT_MIN_RP_KWH", "ELCOM_CHANGE_PCT"),
    "municipality_fee_rp_kwh": (2, "ELCOM_CHANGE_PCT"),
    "kev_rp_kwh": (2, "ELCOM_CHANGE_PCT"),
}
REPORTER_SHARES = ("solar_potential_pct", "ev_share_pct", "renewable_heating_pct")
REPORTER_FIELDS = {
    **{field: ("REPORTER_SHARE_POINTS", None) for field in REPORTER_SHARES},
    "solar_installed_kwp": (100, "REPORTER_CHANGE_PCT"),
    "electricity_consumption_mwh": (100, "REPORTER_CHANGE_PCT"),
    "renewable_production_mwh": (100, "REPORTER_CHANGE_PCT"),
}
REPORTER_REQUIRED_MEASUREMENTS = REPORTER_FIELDS.keys() - {"solar_installed_kwp"}
SONNENDACH_FIELDS = {
    "total_roof_area_m2": (1000, "SONNENDACH_CHANGE_PCT"),
    "suitable_roof_area_m2": (1000, "SONNENDACH_CHANGE_PCT"),
    "potential_kwh_year": (10_000, "SONNENDACH_CHANGE_PCT"),
    "potential_kwp": (10, "SONNENDACH_CHANGE_PCT"),
    "utilization_pct": (10, "SONNENDACH_CHANGE_PCT"),
}
SOURCES = {
    "elcom": (ELCOM_FIELDS, "ELCOM_DROP_PCT"),
    "energie_reporter": (REPORTER_FIELDS, "REPORTER_DROP_PCT"),
    "sonnendach": (SONNENDACH_FIELDS, "SONNENDACH_DROP_PCT"),
}


def limit(name):
    key = "PUBLIC_DATA_" + name
    raw = current_app.config.get(key) if has_app_context() else None
    value = float(os.getenv(key, LIMITS[name]) if raw is None else raw)
    if not isfinite(value) or value < 0:
        raise ValueError(f"Invalid {key}")
    return value


def _digest(value):
    payload = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(payload.encode()).hexdigest()


def _json_value(value):
    # JSONB cannot represent IEEE non-finite values.
    if isinstance(value, float) and not isfinite(value):
        return str(value)
    return value


def _records(source, rows):
    fields, _ = SOURCES[source]
    records = {}
    for row in rows:
        if source == "elcom":
            key = (row.get("operator_name") or "", row.get("category") or "")
        else:
            key = row["bfs_number"]
        records[key] = {
            field: _json_value(float(row[field]))
            if row.get(field) is not None
            else None
            for field in fields
        }
        # Compare unknown legacy capacity conservatively.
        flags = row.get("data_sources")
        if (
            source == "energie_reporter"
            and isinstance(flags, dict)
            and flags.get("sonnendach_installed_kwp") is True
            and flags.get("reporter_installed_kwp") is not True
        ):
            records[key]["solar_installed_kwp"] = None
    return records


def baseline(cur, source, scope):
    rows = db.public_data_baseline(cur, source, scope)
    records = _records(source, rows)
    years = sorted({row["year"] for row in rows}) if source == "elcom" else []
    labels = (
        sorted((row["bfs_number"], row.get("name"), row.get("kanton")) for row in rows)
        if source == "energie_reporter"
        else []
    )
    return records, _digest([years, labels, sorted(records.items())])


def reporter_write_baseline(cur, rows):
    published = db.reporter_write_baseline_rows(
        cur, sorted({row["bfs_number"] for row in rows})
    )
    labels = sorted(
        (row["bfs_number"], row["name"], row["kanton"], row["population"])
        for row in published
    )
    records = _records("energie_reporter", published)
    return _digest([labels, sorted(records.items())])


def _record_changed(fields, previous, incoming, *, required):
    for field, (floor, change_pct) in fields.items():
        old = previous[field]
        new = incoming[field]
        if isinstance(old, (int, float)) and (
            isinstance(new, str) or (field in required and new is None)
        ):
            return True
        if not isinstance(old, (int, float)) or not isinstance(new, (int, float)):
            continue
        absolute = limit(floor) if isinstance(floor, str) else floor
        relative = abs(old) * limit(change_pct) / 100 if change_pct else 0
        if abs(new - old) > max(absolute, relative):
            return True
    return False


def fingerprint(source, scope, rule, baseline_id, payload):
    return _digest([source, scope, rule, baseline_id, payload])


def release_fingerprint(source, scope, rule, baseline_id, delivery_id):
    """Identify an approved delivery regardless of its row order."""
    return fingerprint(source, scope, rule, baseline_id, delivery_id)


def _normalize(rows):
    return [{field: _json_value(value) for field, value in row.items()} for row in rows]


def _delivery_id(source, payload):
    if source == "solar_forecast":
        return payload["header"]["version"]
    if source == "elcom":
        # Preserve the precedence of duplicates for the same tariff.
        ordered = sorted(
            payload,
            key=lambda row: (row.get("operator_name") or "", row.get("category") or ""),
        )
    else:
        ordered = sorted(payload, key=lambda row: row["bfs_number"])
    return _digest(ordered)


def remember_delivery_id(cur, batch):
    """Backfill a legacy hold while its original payload is available."""
    delivery_id = batch["delivery_id"]
    if delivery_id is None and batch["payload"] is not None:
        delivery_id = _delivery_id(batch["source"], batch["payload"])
        db.set_public_data_delivery_id(cur, batch["id"], delivery_id)
    return delivery_id


def held_delivery(cur, source, scope, payload, *, delivery_id=None):
    delivery_id = delivery_id or _delivery_id(source, payload)
    for batch in db.find_public_data_holds(cur, source, scope, delivery_id):
        stored_id = remember_delivery_id(cur, batch)
        if stored_id is not None:
            matches = stored_id == delivery_id
        else:
            # Legacy discarded holds retain only the order-sensitive fingerprint.
            if callable(payload):
                payload = payload()
            matches = batch["fingerprint"] == fingerprint(
                source, scope, batch["rule"], batch["baseline"], payload
            )
        if matches:
            return {key: batch[key] for key in ("id", "source", "rule", "scope")}, False
    return None


def held_rows(cur, source, scope, rows):
    return held_delivery(cur, source, scope, _normalize(rows))


def held_reporter_municipalities(cur, rows):
    """Respect holds from before Reporter refreshes used bulk scopes."""
    by_scope = {str(row["bfs_number"]): row for row in rows}
    if by_scope:
        for scope in db.find_reporter_municipality_hold_scopes(cur, list(by_scope)):
            if held := held_rows(cur, "energie_reporter", scope, [by_scope[scope]]):
                return held
    return None


def hold(
    cur,
    source,
    scope,
    rule,
    baseline_id,
    payload,
    *,
    delivery_id=None,
    reporter_write_baseline=None,
    reporter_relabel_members=None,
):
    return db.save_public_data_hold(
        cur,
        source,
        scope,
        rule,
        fingerprint(source, scope, rule, baseline_id, payload),
        baseline_id,
        payload,
        delivery_id or _delivery_id(source, payload),
        reporter_write_baseline=reporter_write_baseline,
        reporter_relabel_members=reporter_relabel_members,
    )


def check(cur, source, scope, rows, *, identity_conflict=False):
    """Return a hold when parsed rows should stay out of publication."""
    normalized = _normalize(rows)
    delivery_id = _delivery_id(source, normalized)
    if held := held_delivery(cur, source, scope, normalized, delivery_id=delivery_id):
        return held
    previous, baseline_id = baseline(cur, source, scope)
    current = _records(source, rows)
    fields, drop_pct = SOURCES[source]
    retained = (
        len(current) if source == "elcom" else len(previous.keys() & current.keys())
    )
    if source == "elcom" and any(
        row.get("total_rp_kwh") is None or isinstance(row["total_rp_kwh"], str)
        for row in normalized
    ):
        rule = "record_range"
    elif retained * 100 < len(previous) * (100 - limit(drop_pct)):
        rule = "record_count_drop"
    elif any(
        isinstance(value, str)
        or (
            value is not None
            and (value < 0 or (field.endswith("_pct") and value > 100))
        )
        for record in current.values()
        for field, value in record.items()
        if source != "elcom"
    ):
        rule = "record_range"
    elif identity_conflict or any(
        _record_changed(
            fields,
            previous[key],
            current[key],
            required=REPORTER_REQUIRED_MEASUREMENTS
            if source == "energie_reporter"
            else (),
        )
        for key in previous.keys() & current.keys()
    ):
        rule = "record_change"
    else:
        return None
    if db.public_data_release_matches(
        cur, release_fingerprint(source, scope, rule, baseline_id, delivery_id)
    ):
        return None
    return hold(
        cur,
        source,
        scope,
        rule,
        baseline_id,
        normalized,
        delivery_id=delivery_id,
        reporter_write_baseline=reporter_write_baseline(cur, rows)
        if source == "energie_reporter"
        else None,
        reporter_relabel_members={
            row["bfs_number"]: row.get("kanton", "").upper() for row in rows
        }
        if identity_conflict and source == "energie_reporter"
        else None,
    )


def alert(held):
    if held is None:
        return None
    batch, created = held
    if created:
        details = dict(batch)
        event = "PUBLIC_DATA_REFRESH_HELD"
        logger.warning(
            "%s source=%s scope=%s id=%s rule=%s",
            event,
            batch["source"],
            batch["scope"],
            batch["id"],
            batch["rule"],
            extra={"event": event, "batch_id": batch["id"], **details},
        )
    with db.public_data_transaction() as cur:
        if db.lock_public_data_alert(cur, batch["id"]):
            sent = _send_alert(batch)
            db.record_public_data_alert(cur, batch["id"], sent)
    return dict(batch)


def _send_alert(batch):
    recipient = (
        current_app.config.get("ADMIN_EMAIL", DEFAULT_ADMIN_EMAIL)
        if has_app_context()
        else os.getenv("ADMIN_EMAIL", DEFAULT_ADMIN_EMAIL)
    )
    body = _(
        "Prüfen Sie die zurückgehaltene Lieferung %(batch)s (%(source)s, %(scope)s, %(rule)s) unter /admin/public-data.",
        batch=batch["id"],
        source=batch["source"],
        scope=batch["scope"],
        rule=batch["rule"],
    )
    sent = email_utils.send_email(
        recipient, _("Öffentliche Datenlieferung prüfen"), body, private=True
    )
    if not sent:
        logger.error("PUBLIC_DATA_ALERT_FAILED id=%s", batch["id"])
    return sent
