# SPDX-License-Identifier: AGPL-3.0-or-later
"""
Email Automation for OpenLEG
Handles scheduled email sequences for user nurturing.
"""

import logging
import time

from flask import current_app, has_app_context

import access_token
import database as db
import public_mail
from email_localization import gettext as _
from email_localization import render_template
from email_utils import send_email
from store import email_queue
from translation_markers import gettext_noop as _N

logger = logging.getLogger(__name__)


def get_email_sequence(platform_name="OpenLEG", *, locale="de_CH"):
    """Return email sequence with dynamic platform name in subjects."""
    return {
        "day_0_welcome": {
            "delay_days": 0,
            "subject": _(
                "Willkommen bei %(platform_name)s! Ihre Nachbarn warten",
                platform_name=platform_name,
                locale=locale,
            ),
            "template": "emails/day_0_welcome.html",
        },
        "day_3_smartmeter": {
            "delay_days": 3,
            "subject": _("Schnelle Frage: Haben Sie einen Smart Meter?", locale=locale),
            "template": "emails/day_3_smartmeter.html",
        },
        "day_7_consumption": {
            "delay_days": 7,
            "subject": _("Optimieren Sie Ihr LEG-Matching", locale=locale),
            "template": "emails/day_7_consumption.html",
        },
        "day_14_formation": {
            "delay_days": 14,
            "subject": _("Ihre LEG-Gemeinschaft kann starten", locale=locale),
            "template": "emails/day_14_formation.html",
        },
    }


# Standalone trigger templates (not part of drip sequence)
TRIGGER_TEMPLATES = {
    "formation_nudge": {
        "subject": _N("Ihre LEG-Gründung wartet"),
        "template": "emails/formation_nudge.html",
    },
}

# Default sequence (backward compatible)
EMAIL_SEQUENCE = get_email_sequence()


def schedule_sequence_for_user(building_id: str, email: str):
    """Schedule the full email sequence for a newly registered user."""
    now = time.time()
    scheduled = 0
    for key, config in EMAIL_SEQUENCE.items():
        send_at = now + (config["delay_days"] * 86400)
        if db.schedule_email(building_id, email, key, send_at):
            scheduled += 1
    logger.info(f"[EMAIL_AUTO] Scheduled {scheduled} emails for {building_id}")
    return scheduled


def notify_new_municipality_interest(
    *,
    bfs_number: int,
    municipality_name: str,
    newcomer_email: str,
    base_url: str = "https://openleg.ch",
):
    """Tell existing verified participants that local demand has grown."""
    recipients = db.get_verified_interest_recipient_preferences(
        bfs_number, exclude_email=newcomer_email
    )
    total = db.get_interest_count(int(bfs_number))
    if total is None:
        total = 1
    sent = 0
    failed = 0
    seen = set()
    for recipient in recipients:
        email = (recipient.get("email") or "").strip().lower()
        if not email or email == newcomer_email.strip().lower() or email in seen:
            continue
        seen.add(email)
        locale = recipient.get("preferred_locale", "de_CH")
        subject = _(
            "Neue LEG-Interessenmeldung in %(municipality_name)s",
            municipality_name=municipality_name,
            locale=locale,
        )
        body = render_template(
            "emails/municipality_interest.html",
            locale=locale,
            municipality_name=municipality_name,
            total=total,
            unsubscribe_url=base_url.rstrip("/") + "/unsubscribe",
        )
        if _send_email(email, subject, body):
            sent += 1
        else:
            failed += 1
    return {"sent": sent, "failed": failed}


def _get_tenant_for_building(building_id: str) -> dict:
    """Load tenant config for a building's city_id."""
    from tenant import DEFAULT_TENANT, get_tenant_config

    building = db.get_building(building_id)
    if building:
        city_id = building.get("city_id", "zurich")
        return get_tenant_config(city_id, db=db)
    return DEFAULT_TENANT.copy()


def process_email_queue(app=None):
    """Process pending emails. Call from cron endpoint."""
    if app is None:
        if not has_app_context():
            raise RuntimeError("Email queue processing requires a Flask app")
        app = current_app

    base_url = app.config["APP_BASE_URL"].rstrip("/")
    db.cleanup_finished_emails()
    pending = db.get_pending_emails(limit=50)
    sent = 0
    failed = 0

    for item in pending:
        email_id = item["id"]
        template_key = item["template_key"]

        # Resolve tenant for this building
        tenant = _get_tenant_for_building(item["building_id"])
        sequence = get_email_sequence(
            tenant.get("platform_name", "OpenLEG"),
            locale=item.get("preferred_locale", "de_CH"),
        )
        config = sequence.get(template_key)
        if not config:
            db.mark_email_failed(email_id, f"Unknown template: {template_key}")
            failed += 1
            continue

        # Build unsubscribe URL
        unsubscribe_url = f"{base_url}/unsubscribe"

        # Get neighbor count for personalization
        neighbor_count = 0
        if item.get("lat") and item.get("lon"):
            neighbor_count = db.get_neighbor_count_near(
                float(item["lat"]), float(item["lon"]), city_id=tenant.get("territory")
            )

        # Get referral code
        referral_code = db.get_referral_code(item["building_id"]) or ""
        referral_link = f"{base_url}/?ref={referral_code}" if referral_code else ""
        ttl_seconds = app.config.get("DASHBOARD_EMAIL_TOKEN_TTL_SECONDS", 86_400)
        dashboard_token = access_token.issue(
            access_token.DASHBOARD,
            db,
            item["building_id"],
            ttl_seconds=ttl_seconds,
        )
        if not dashboard_token:
            db.mark_email_failed(email_id, "Dashboard access token could not be issued")
            failed += 1
            continue
        dashboard_url = access_token.access_url(
            access_token.DASHBOARD, base_url, dashboard_token
        )

        # Render template with tenant context
        try:
            with app.app_context():
                html_body = render_template(
                    config["template"],
                    locale=item.get("preferred_locale", "de_CH"),
                    email=item["email"],
                    address=item.get("address", ""),
                    neighbor_count=neighbor_count,
                    unsubscribe_url=unsubscribe_url,
                    referral_link=referral_link,
                    site_url=base_url,
                    dashboard_url=dashboard_url,
                    tenant=tenant,
                    platform_name=tenant.get("platform_name", "OpenLEG"),
                    city_name=tenant.get("city_name", "Zürich"),
                    primary_color=tenant.get("primary_color", "#c7021a"),
                    contact_email=tenant.get("contact_email", "hallo@openleg.ch"),
                    utility_name=tenant.get("utility_name", "Netzbetreiber"),
                )
        except Exception as e:
            logger.error(f"[EMAIL_AUTO] Template render error for {template_key}: {e}")
            db.mark_email_failed(email_id, str(e))
            failed += 1
            continue

        # Send email
        success = _send_email(item["email"], config["subject"], html_body)
        if success:
            db.mark_email_sent(email_id)
            sent += 1
        else:
            db.mark_email_failed(email_id, "SMTP delivery failed")
            failed += 1

    with app.app_context():
        public_sent, public_failed, public_total = process_public_mail()
    sent += public_sent
    failed += public_failed
    total = len(pending) + public_total
    logger.info(
        f"[EMAIL_AUTO] Processed queue: {sent} sent, {failed} failed, {total} total"
    )
    return {"sent": sent, "failed": failed, "total": total}


def process_public_mail():
    """Dispatch the public intake jobs from the scheduled email queue."""
    sent = failed = 0
    with email_queue.pending_public_emails() as pending:
        for item in pending:
            try:
                outcome = (
                    "uncertain"
                    if item["public_dispatch_claimed"]
                    else public_mail.dispatch(item)
                )
            except Exception as error:
                # DB and SMTP errors can include the submitted address or form data.
                logger.warning(
                    "Public mail job %s (%s) failed: %s",
                    item["id"],
                    item["template_key"],
                    type(error).__name__,
                )
                outcome = "failed"
            email_queue.finish_public_email(item["id"], outcome)
            sent += outcome == "sent"
            failed += outcome in ("failed", "uncertain")
    return sent, failed, len(pending)


def _send_email(to_email: str, subject: str, html_body: str) -> bool:
    """Send a single email via SMTP."""
    return send_email(to_email, subject, html_body, html=True)
