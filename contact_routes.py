# SPDX-License-Identifier: AGPL-3.0-or-later
"""Public topic forms that open contact cases.

The pages exist only where AgentMail sending is configured; otherwise every
topic responds as not found. A spam-looking submit gets the normal success
page, and no case is created and no mail is sent.
"""

import logging

from flask import Blueprint, abort, current_app, render_template, request
from werkzeug.exceptions import ServiceUnavailable

import contact_cases
from i18n import select_locale
from security_extensions import limiter
from store import contact_case

logger = logging.getLogger(__name__)

contact_bp = Blueprint("contact", __name__, url_prefix="/kontakt")


@contact_bp.app_context_processor
def _contact_case_context():
    return {
        "contact_cases_enabled": contact_cases.enabled(),
        "contact_case_retention_months": contact_case.CLOSED_CASE_RETENTION_MONTHS,
    }


def _page(
    topic,
    *,
    values=None,
    errors=None,
    submitted=False,
    expired=False,
    filled_for=0.0,
    nonce=None,
    status=200,
):
    return render_template(
        "contact/topic_form.html",
        topic=topic,
        values=values or {},
        errors=errors or {},
        submitted=submitted,
        expired=expired,
        form_token=contact_cases.issue_form_token(filled_for, nonce),
        honeypot_field=contact_cases.HONEYPOT_FIELD,
        timing_field=contact_cases.TIMING_FIELD,
        site_url=current_app.config["SITE_URL"],
    ), status


@contact_bp.route("/<slug>", methods=["GET", "POST"])
@limiter.limit("5 per hour;20 per day", methods=["POST"])
def topic_form(slug):
    topic = contact_cases.topic_for_slug(slug)
    if topic is None or not contact_cases.enabled():
        abort(404)
    if request.method != "POST":
        # Flask answers HEAD through this view too; only POST may write.
        return _page(topic)
    form_nonce = contact_cases.accepted_form_nonce(request.form)
    values, errors = contact_cases.validate(topic, request.form)
    if form_nonce is None:
        try:
            renew = contact_cases.form_needs_renewal(request.form)
        except contact_case.ContactCaseStoreError:
            raise ServiceUnavailable from None
        if renew:
            # Keep the draft; the fresh token in the page allows a new send.
            return _page(
                topic,
                values=values,
                expired=True,
                filled_for=contact_cases.filled_for(request.form),
                nonce=contact_cases.draft_nonce(request.form),
            )
        return _page(topic, submitted=True)
    if errors:
        return _page(
            topic,
            values=values,
            errors=errors,
            filled_for=contact_cases.filled_for(request.form),
            nonce=form_nonce,
            status=422,
        )
    try:
        case, created = contact_cases.open_case(
            contact_cases.form_case(
                topic, values, locale=select_locale(), form_nonce=form_nonce
            )
        )
    except contact_case.ContactCaseStoreError:
        raise ServiceUnavailable from None
    if not created:
        # A replayed token: same page as a first submit, no case, no mail.
        return _page(topic, submitted=True)
    try:
        contact_cases.send_confirmation(case)
    except contact_case.ContactCaseStoreError:
        # The case is saved; the admin page shows the pending confirmation.
        logger.warning("Could not record a contact case confirmation outcome")
    return _page(topic, submitted=True)
