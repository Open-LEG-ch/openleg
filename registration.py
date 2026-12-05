# SPDX-License-Identifier: AGPL-3.0-or-later
"""Registration validation and orchestration."""

import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from locale_policy import require_recipient_locale
from translation_markers import gettext_noop

CONSENT_VERSION = "2026-01-01"
ALLOWED_ROLES = {
    "owner",
    "tenant",
    "solar_producer",
    "local_business",
    "municipality_organisation",
}


@dataclass(frozen=True, kw_only=True)
class RegistrationDeps:
    security: Any
    enqueue_confirmation: Callable[..., Any]
    find_provisional_matches: Callable[..., Any]
    collect_building_locations: Callable[..., Any]


class RegistrationError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.message = message
        self.status = status


def coerce_bool(value):
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "ja", "on")
    return False


def parse_consents(raw_consents):
    consents = {} if raw_consents is None else raw_consents
    if not isinstance(consents, dict):
        raise RegistrationError(gettext_noop("Bitte senden Sie ein JSON-Objekt."))
    version = consents.get("consent_version")
    if version is None or version == "":
        version = CONSENT_VERSION
    if (
        not isinstance(version, str)
        or len(version) > 16
        or re.search(r"[\x00\ud800-\udfff]", version)
    ):
        raise RegistrationError(
            gettext_noop("Der Text ist zu lang oder enthält ungültige Zeichen.")
        )
    return {
        "share_with_neighbors": coerce_bool(consents.get("share_with_neighbors")),
        "share_with_utility": False,
        "updates_opt_in": coerce_bool(consents.get("updates_opt_in")),
        "consent_version": version,
        "consent_timestamp": time.time(),
    }


def parse_roles(raw_roles):
    if raw_roles is None:
        return []
    if not isinstance(raw_roles, list):
        raise RegistrationError(gettext_noop("Bitte wählen Sie gültige Rollen aus."))
    roles = []
    for raw_role in raw_roles:
        role = raw_role.strip() if isinstance(raw_role, str) else ""
        if role not in ALLOWED_ROLES:
            raise RegistrationError(
                gettext_noop("Bitte wählen Sie gültige Rollen aus.")
            )
        if role not in roles:
            roles.append(role)
    return roles


def register(data, *, city_id, user_type, deps: RegistrationDeps):
    security = deps.security
    try:
        preferred_locale = require_recipient_locale(
            data.get("preferred_locale", "de_CH")
        )
    except ValueError as error:
        raise RegistrationError(
            gettext_noop("Bitte wählen Sie eine gültige Sprache.")
        ) from error
    phone = (data.get("phone") or "").strip()
    email = (data.get("email") or "").strip()
    profile = data.get("profile")
    referral_code = (data.get("referral_code") or "").strip()
    roles = parse_roles(data.get("roles"))
    raw_has_solar = data.get("has_solar")
    has_solar = coerce_bool(raw_has_solar) if raw_has_solar is not None else None

    is_valid_email, normalized_email, email_error = security.validate_email_address(
        email
    )
    if not is_valid_email:
        raise RegistrationError(email_error)
    email = normalized_email

    if phone:
        is_valid_phone, normalized_phone, phone_error = security.validate_phone(phone)
        if not is_valid_phone:
            raise RegistrationError(phone_error)
        phone = normalized_phone

    if not profile:
        raise RegistrationError(gettext_noop("Profildaten fehlen."))
    building_id = profile.get("building_id")
    is_valid_id, id_error = security.validate_building_id(building_id)
    if not is_valid_id:
        raise RegistrationError(id_error)

    lat = profile.get("lat")
    lon = profile.get("lon")
    is_valid_coords, coords_error = security.validate_coordinates(lat, lon)
    if not is_valid_coords:
        raise RegistrationError(coords_error)

    consents = parse_consents(data.get("consents"))

    cluster_info = deps.find_provisional_matches(profile)
    locations = deps.collect_building_locations(
        city_id=city_id,
        bfs_number=profile.get("bfs_number"),
        exclude_building_id=building_id,
    )
    payload = {
        "buildings": locations,
        "match_found": bool(cluster_info),
        # Legacy acceptance flag. It is independent of delivery and the quota.
        "verification_email_sent": True,
        "referral_link": None,
    }
    if cluster_info:
        payload["cluster_info"] = cluster_info
    deps.enqueue_confirmation(
        email,
        locale=preferred_locale,
        building_id=building_id,
        profile={
            field: profile.get(field)
            for field in (
                "address",
                "lat",
                "lon",
                "plz",
                "building_type",
                "annual_consumption_kwh",
                "potential_pv_kwp",
                "bfs_number",
                "municipality_name",
                "canton",
            )
            if field in profile
        },
        consents=consents,
        user_type=user_type,
        phone=phone,
        referral_code=referral_code,
        city_id=city_id,
        roles=roles,
        has_solar=has_solar,
    )
    return payload
