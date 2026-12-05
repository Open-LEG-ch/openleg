# SPDX-License-Identifier: AGPL-3.0-or-later
"""Queue validated public submissions and resolve their recipients at dispatch."""

import logging
import uuid

from flask import current_app
from flask_limiter.util import get_remote_address
from werkzeug.exceptions import ServiceUnavailable

import access_token
import database as db
import email_utils
from email_localization import gettext, recipient_locale
from i18n import localized_url, select_locale
from locale_policy import resolve_locale
from security_extensions import RecipientMailAttempt
from store import email_queue, interest, token, verein
from store.municipality import municipality_claim_delivery_address

logger = logging.getLogger(__name__)


def enqueue(purpose, email, *, locale=None, **references):
    """Hand validated intake to the queue without looking up recipients."""
    try:
        email_queue.schedule_public_email(
            purpose,
            email,
            {"locale": locale or select_locale(), **references},
            source=get_remote_address(),
        )
    except Exception:
        logger.error("Could not enqueue public mail request for %s", purpose)
        raise ServiceUnavailable from None


def _base_url():
    return current_app.config["APP_BASE_URL"].rstrip("/")


def _access_url(purpose, target_id, ttl, locale):
    secret = access_token.issue(purpose, db, target_id, ttl_seconds=ttl)
    if not secret:
        raise RuntimeError("Could not issue access token")
    return localized_url(access_token.access_url(purpose, _base_url(), secret), locale)


def _dashboard(item, attempt):
    email = item["email"]
    ids = [
        profile["building_id"].strip()
        for profile in db.get_building_by_email(email, raise_on_failure=True) or ()
        if (profile.get("building_id") or "").strip()
    ]
    if not ids or not attempt.reserve(email):
        return None
    links = {}
    for building_id in ids:
        profile = db.get_building(building_id)
        locale = recipient_locale(profile, email)
        try:
            url = _access_url(
                access_token.DASHBOARD,
                building_id,
                current_app.config["DASHBOARD_ACCESS_TOKEN_TTL_SECONDS"],
                locale,
            )
        except RuntimeError:
            logger.warning("Could not issue one dashboard access link")
            continue
        links.setdefault(locale, []).append(url)
    if not links:
        raise RuntimeError("Could not issue any dashboard access links")
    return (
        " / ".join(
            gettext("Ihr Dashboard-Zugangslink", locale=locale) for locale in links
        ),
        "\n\n".join(
            gettext(
                "Öffnen Sie Ihr Dashboard über diesen Link:\n\n"
                "%(url)s\n\n"
                "Falls Sie diesen Link nicht angefordert haben, können Sie diese "
                "E-Mail ignorieren.",
                url="\n".join(urls),
                locale=locale,
            )
            for locale, urls in links.items()
        ),
    )


def _municipality(item, attempt):
    payload = item["public_payload"]
    municipality_id = payload.get("municipality_id")
    matches = db.get_approved_municipality_claims_by_email(
        item["email"], municipality_id=municipality_id, strict=True
    )
    if not matches:
        return "cancelled"
    if len(matches) > 1:
        # Only one delivery occupies the public queue slot at a time.
        municipality_id = matches[0]["id"]
        email_queue.scope_municipality_mail(
            item["id"],
            {
                **payload,
                "municipality_id": municipality_id,
                "remaining_municipality_ids": [row["id"] for row in matches[1:]],
            },
        )
    municipality = matches[0]
    approved_email = municipality["admin_email"]
    email = municipality_claim_delivery_address(approved_email)
    if not email:
        return "cancelled"
    if not attempt.reserve(email):
        if attempt.capped and (municipality_id is not None or item["retry_count"]):
            return "deferred"
        return "cancelled"
    admin_id = municipality.get("admin_building_id")
    locale = recipient_locale(
        db.get_building(admin_id) if admin_id else None, approved_email
    )
    url = _access_url(access_token.MUNICIPALITY, municipality["id"], 900, locale)
    message = (
        gettext("Ihr Gemeinde-Dashboard-Zugangslink", locale=locale),
        gettext(
            "Öffnen Sie Ihr Gemeinde-Dashboard über diesen Link:\n\n"
            "%(url)s\n\nFalls Sie diesen Link nicht angefordert haben, "
            "können Sie diese E-Mail ignorieren.",
            locale=locale,
            url=url,
        ),
    )

    return _send_claimed(item, attempt, email, message)


def _utility_link(client, email, attempt):
    if not client or not attempt.reserve(email):
        return None
    locale = recipient_locale(client, email, email_field="contact_email")
    ttl = 900
    url = _access_url(access_token.UTILITY, client["client_id"], ttl, locale)
    return (
        gettext("OpenLEG: Ihr Login-Link", locale=locale),
        gettext(
            "Guten Tag,\n\nKlicken Sie auf den folgenden Link, um sich bei OpenLEG anzumelden:\n\n"
            "%(url)s\n\nDieser Link ist %(minutes)s Minuten gültig.\n\nIhr OpenLEG-Team",
            locale=locale,
            url=url,
            minutes=ttl // 60,
        ),
    )


def _utility_access(item, attempt):
    email = item["email"]
    return _utility_link(
        db.get_utility_client_by_email(email, raise_on_failure=True), email, attempt
    )


def _utility_registration(item, attempt):
    email = item["email"]
    if db.get_utility_client_by_email(email, raise_on_failure=True):
        return None
    locale, fields = _intake(item)
    client_id = fields["client_id"]

    def prepared(cur):
        email_queue.prepare_public_email(
            cur, item["id"], "utility_registration_link", {"client_id": client_id}
        )

    if not db.save_utility_client(
        contact_email=email, preferred_locale=locale, on_saved=prepared, **fields
    ):
        raise RuntimeError("Could not save utility client")
    db.track_event(
        "utility_registered",
        None,
        {
            "client_id": client_id,
            "company": fields["company_name"],
            "kanton": fields["kanton"],
        },
    )
    return _utility_link(
        {"client_id": client_id, "contact_email": email, "preferred_locale": locale},
        email,
        attempt,
    )


def _utility_registration_link(item, attempt):
    email = item["email"]
    client = db.get_utility_client_by_email(email, raise_on_failure=True)
    if not client or client["client_id"] != item["public_payload"]["client_id"]:
        return None
    return _utility_link(client, email, attempt)


def _intake(item):
    payload = item["public_payload"].copy()
    return payload.pop("locale"), payload


def _building_registration(item, attempt):
    email = item["email"]
    locale, fields = _intake(item)
    presentation = fields.pop("presentation")
    referral_code = fields.pop("referral_code")
    referrer = (
        db.get_building_by_referral_code(referral_code) if referral_code else None
    )
    fields["referrer_id"] = referrer.get("building_id") if referrer else None
    building_id = fields["building_id"]
    reference = {"building_id": building_id, "presentation": presentation}

    def prepared(cur, row):
        reference["revision"] = row["verification_revision"]
        reference["requested_at"] = row["verification_requested_at"].isoformat()
        email_queue.prepare_public_email(
            cur, item["id"], "building_confirmation", reference
        )

    try:
        saved = db.save_building(
            email=email,
            preferred_locale=locale,
            queued_at=item["created_at"],
            on_saved=prepared,
            **fields,
        )
    except db.VerifiedRegistrationConflict:
        return None
    if not saved:
        raise RuntimeError("Could not save building")
    db.track_event(
        "registration",
        building_id,
        {"type": fields["user_type"], "city_id": fields["city_id"]},
    )
    return _building_confirmation({**item, "public_payload": reference}, attempt)


def _building_confirmation(item, attempt):
    payload = item["public_payload"]
    issued = token.issue_building_verification(
        payload["building_id"],
        item["email"],
        payload["revision"],
        payload["requested_at"],
        reserve_mail=attempt.reserve,
    )
    if issued is None:
        return None
    secret, locale = issued
    name = payload["presentation"]["platform_name"]
    city = payload["presentation"]["city_name"]
    return (
        gettext(
            "%(platform_name)s: Interessenmeldung bestätigen",
            platform_name=name,
            locale=locale,
        ),
        gettext(
            "Bestätigen Sie Ihre Interessenmeldung für eine Lokale "
            "Elektrizitätsgemeinschaft (LEG) in %(city_name)s:\n\n"
            "%(verification_url)s\n\n"
            "Erst danach wird Ihre Anmeldung anonym gezählt. Wir informieren Sie, "
            "wenn weitere bestätigte Interessierte aus derselben Gemeinde dazukommen.\n\n"
            "Falls Sie sich nicht angemeldet haben, ignorieren Sie diese E-Mail.\n\n"
            "Ihr %(platform_name)s-Team",
            city_name=city,
            verification_url=localized_url(f"{_base_url()}/confirm/{secret}", locale),
            platform_name=name,
            locale=locale,
        ),
    )


def _coverage_intake(item, attempt):
    locale, fields = _intake(item)
    reference = {"request_id": fields["request_id"]}

    def prepared(cur):
        email_queue.prepare_public_email(cur, item["id"], "coverage_link", reference)

    if not db.save_coverage_request(
        email=item["email"], preferred_locale=locale, on_saved=prepared, **fields
    ):
        raise RuntimeError("Could not save coverage request")
    return _coverage_link({**item, "public_payload": reference}, attempt)


def _coverage_link(item, attempt):
    issued = interest.issue_coverage_verification(
        item["public_payload"]["request_id"],
        item["email"],
        reserve_mail=attempt.reserve,
    )
    if issued is None:
        return None
    secret, locale = issued
    return (
        gettext("OpenLEG: Interessenmeldung bestätigen", locale=locale),
        gettext(
            "Bestätigen Sie Ihre Interessenmeldung:\n\n%(verification_url)s\n\nErst danach wird Ihre Anmeldung anonym gezählt. Falls Sie sich nicht angemeldet haben, ignorieren Sie diese E-Mail.",
            verification_url=localized_url(
                f"{_base_url()}/interest/confirm/{secret}", locale
            ),
            locale=locale,
        ),
    )


def _deletion(item, attempt):
    email = item["email"]
    matches = [
        match["building_id"]
        for match in db.get_building_by_email(email, raise_on_failure=True) or ()
        if match.get("building_id")
    ]
    if matches and not attempt.reserve(email):
        return None

    tokens = []
    for building_id in matches:
        secret = str(uuid.uuid4())
        if db.save_token(secret, building_id, "unsubscribe", ttl_seconds=3600):
            tokens.append(secret)
    tokens.extend(
        db.create_coverage_deletion_tokens(
            email,
            reserve_mail=None if matches else attempt.reserve,
            raise_on_failure=True,
        )
    )
    if not tokens:
        if matches:
            raise RuntimeError("Could not issue any deletion links")
        return None

    links = {}
    for secret in tokens:
        locale = resolve_locale(db.get_deletion_recipient_locale(secret, email))
        links.setdefault(locale, []).append(
            localized_url(f"{_base_url()}/unsubscribe/{secret}", locale)
        )
    return (
        " / ".join(
            gettext("OpenLEG: Löschung bestätigen", locale=locale) for locale in links
        ),
        "\n\n".join(
            gettext(
                "Bestätigen Sie die Löschung Ihres Adressprofils oder Ihrer offenen "
                "Gebietsanfrage bei OpenLEG über "
                "diesen Link:\n\n%(unsubscribe_url)s\n\n"
                "Jeder Link bezieht sich auf einen einzelnen Eintrag. "
                "Der Link ist eine Stunde gültig. Falls Sie die Löschung "
                "nicht angefordert haben, ignorieren Sie diese E-Mail.",
                unsubscribe_url="\n".join(urls),
                locale=locale,
            )
            for locale, urls in links.items()
        ),
    )


def _verein_access(item, attempt):
    access = db.request_verein_applicant_access(
        item["email"], reserve_mail=attempt.reserve
    )
    if access is None:
        return None
    locale = access["locale"]
    link = localized_url(
        f"{_base_url()}/verein/mitglied/zugang/{access['token']}", locale
    )
    return (
        gettext("Verein: persönlicher Zugang", locale=locale),
        gettext(
            "Öffnen Sie Ihren persönlichen Vereinszugang:\n\n%(link)s\n\nDer Link ist eine Stunde gültig und einmal verwendbar.",
            link=link,
            locale=locale,
        ),
    )


def _verein_prepared(item):
    def prepared(cur, digest):
        email_queue.prepare_public_email(
            cur, item["id"], "verein_confirmation", {"prior_hash": digest}
        )

    return prepared


def _verein_application(item, attempt):
    locale, fields = _intake(item)
    secret = db.submit_verein_application(
        email=item["email"],
        locale=locale,
        reserve_mail=attempt.reserve,
        on_prepared=_verein_prepared(item),
        queue_id=item["id"],
        **fields,
    )
    return _verein_confirmation_message(secret, locale) if secret else None


def _verein_confirmation(item, attempt):
    issued = verein.retry_application_confirmation(
        item["email"],
        item["public_payload"]["prior_hash"],
        reserve_mail=attempt.reserve,
        on_prepared=_verein_prepared(item),
    )
    return _verein_confirmation_message(*issued) if issued else None


def _verein_confirmation_message(secret, locale):
    link = localized_url(f"{_base_url()}/verein/bestaetigen/{secret}", locale)
    return (
        gettext("Verein: E-Mail bestätigen", locale=locale),
        gettext(
            "Bestätigen Sie Ihre E-Mail für den Mitgliedsantrag:\n\n%(link)s\n\nDie Bestätigung ist noch keine Aufnahme. Der Vorstand prüft den Antrag.",
            link=link,
            locale=locale,
        ),
    )


_HANDLERS = {
    "dashboard_access": _dashboard,
    "utility_access": _utility_access,
    "utility_registration": _utility_registration,
    "utility_registration_link": _utility_registration_link,
    "building_registration": _building_registration,
    "building_confirmation": _building_confirmation,
    "coverage_confirmation": _coverage_intake,
    "coverage_link": _coverage_link,
    "deletion_confirmation": _deletion,
    "verein_access": _verein_access,
    "verein_application": _verein_application,
    "verein_confirmation": _verein_confirmation,
}


def dispatch(item):
    purpose = item["template_key"]
    verein = purpose.startswith("verein_")
    with RecipientMailAttempt(verein_application=verein, purpose=purpose) as attempt:
        # The SMTP helper simulates delivery in dev mode. Verein requires real mail.
        if verein and not email_utils.EMAIL_ENABLED:
            raise RuntimeError("Verein mail is disabled")
        if purpose == "municipality_access":
            return _municipality(item, attempt)
        message = _HANDLERS[purpose](item, attempt)
        if message is None:
            return "deferred" if attempt.capped and item["retry_count"] else "cancelled"
        return _send_claimed(item, attempt, item["email"], message)


def _send_claimed(item, attempt, email, message):
    email_queue.claim_public_dispatch(item["id"])
    try:
        delivery = attempt.send(
            email_utils.send_email, email, *message, private=True, detailed=True
        )
    except Exception:
        return "uncertain"
    if delivery is email_utils.SendOutcome.AMBIGUOUS:
        return "uncertain"
    return "sent" if delivery in (email_utils.SendOutcome.ACCEPTED, True) else "failed"
