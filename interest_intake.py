# SPDX-License-Identifier: AGPL-3.0-or-later
"""Validation and orchestration for unresolved address interest."""

import re
import uuid

import registration
from locale_policy import require_recipient_locale
from translation_markers import gettext_noop


class InterestIntakeError(Exception):
    """Validation failure with a message intended for the public response."""

    def __init__(self, message):
        super().__init__(message)
        self.message = message


def submit(data, *, db, security, enqueue_confirmation):
    if not isinstance(data, dict):
        raise InterestIntakeError(gettext_noop("Bitte senden Sie ein JSON-Objekt."))
    try:
        preferred_locale = require_recipient_locale(
            data.get("preferred_locale", "de_CH")
        )
    except ValueError as locale_error:
        raise InterestIntakeError(
            gettext_noop("Bitte wählen Sie eine gültige Sprache.")
        ) from locale_error
    email = (data.get("email") or "").strip()
    valid, email, error = security.validate_email_address(email)
    if not valid:
        raise InterestIntakeError(error)

    plz = str(data.get("plz") or "").strip()
    if not re.fullmatch(r"[1-9]\d{3}", plz):
        raise InterestIntakeError(
            gettext_noop("Bitte geben Sie eine gültige Schweizer PLZ an.")
        )
    municipality_name = security.sanitize_string(
        data.get("municipality_name") or "", max_length=120
    )
    if len(municipality_name) < 2:
        raise InterestIntakeError(gettext_noop("Bitte geben Sie Ihre Gemeinde an."))
    address = security.sanitize_string(data.get("address") or "", max_length=200)
    try:
        roles = registration.parse_roles(data.get("roles"))
    except registration.RegistrationError as error:
        raise InterestIntakeError(error.message) from error
    raw_has_solar = data.get("has_solar")
    has_solar = (
        registration.coerce_bool(raw_has_solar) if raw_has_solar is not None else None
    )

    matches = db.search_municipality_profiles(municipality_name, limit=10)
    municipality = next(
        (
            row
            for row in matches
            if (row.get("name") or "").casefold() == municipality_name.casefold()
        ),
        None,
    )
    bfs_number = municipality.get("bfs_number") if municipality else None
    canton = municipality.get("kanton") if municipality else None
    canonical_name = municipality.get("name") if municipality else municipality_name

    request_id = str(uuid.uuid4())
    enqueue_confirmation(
        email,
        locale=preferred_locale,
        request_id=request_id,
        address=address,
        plz=plz,
        municipality_name=canonical_name,
        canton=canton,
        bfs_number=bfs_number,
        roles=roles,
        has_solar=has_solar,
    )
    return {
        "accepted": True,
        "message": gettext_noop(
            "Falls wir eine E-Mail an diese Adresse senden können, erhalten Sie einen "
            "Bestätigungslink. Versuchen Sie es später erneut, falls keine E-Mail ankommt."
        ),
    }
