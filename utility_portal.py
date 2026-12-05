# SPDX-License-Identifier: AGPL-3.0-or-later
"""
OpenLEG Utility Portal Blueprint.
Self-service portal for energy utilities (VNB/EVU) to manage their LEG platform.
Routes: /utility/*
"""

import hashlib
import hmac
import logging
import os
import re
import secrets
import uuid
from functools import wraps

from flask import (
    Blueprint,
    abort,
    current_app,
    g,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    url_for,
)

import access_token
import database as db
import security_utils
from cantons import SWISS_CANTONS
from email_localization import gettext, recipient_locale
from email_utils import send_email
from i18n import gettext as _
from i18n import localized_url, select_locale
from locale_policy import normalize_locale
from security_extensions import RecipientMailAttempt, limiter

logger = logging.getLogger(__name__)

utility_bp = Blueprint("utility", __name__, url_prefix="/utility")

MAGIC_LINK_TTL = 900  # 15 minutes


def _site_url():
    return current_app.config["APP_BASE_URL"].rstrip("/")


def _get_current_client():
    """Get current logged-in utility client from session."""
    client_id = session.get("utility_client_id")
    if not client_id:
        return None
    return db.get_utility_client(client_id)


def require_utility_auth(f):
    """Require authenticated utility client session."""

    @wraps(f)
    def decorated(*args, **kwargs):
        client = _get_current_client()
        if not client:
            return redirect(url_for("utility.login_page"))
        g.utility_client = client
        return f(*args, **kwargs)

    return decorated


# --- Registration ---


@utility_bp.route("/register", methods=["GET"])
def register_page():
    return render_template(
        "utility/register.html", site_url=_site_url(), tenant=getattr(g, "tenant", {})
    )


@utility_bp.route("/register", methods=["POST"])
@limiter.limit("5 per minute", override_defaults=False)
def register():
    data = request.get_json(silent=True) if request.is_json else request.form.to_dict()
    if not isinstance(data, dict):
        return jsonify(error=_("Bitte senden Sie ein JSON-Objekt.")), 400

    fields = {}
    for field, max_length in (
        ("company_name", 255),
        ("contact_name", 255),
        ("contact_email", None),
        ("contact_phone", None),
        ("vnb_name", 255),
        ("kanton", None),
    ):
        value = data.get(field)
        if value is None:
            value = ""
        if (
            not isinstance(value, str)
            or re.search(r"[\x00\ud800-\udfff]", value)
            or (max_length is not None and len(value.strip()) > max_length)
        ):
            return jsonify(
                error=_("Der Text ist zu lang oder enthält ungültige Zeichen.")
            ), 400
        fields[field] = value.strip()

    company_name = fields["company_name"]
    if not company_name or not fields["contact_email"]:
        return jsonify({"error": _("Firmenname und E-Mail sind erforderlich.")}), 400

    is_valid, contact_email, error = security_utils.validate_email_address(
        fields["contact_email"]
    )
    if not is_valid:
        return jsonify({"error": _(error)}), 400
    if len(contact_email) > 255:
        return jsonify(error=_("E-Mail-Adresse ist zu lang")), 400

    contact_phone = fields["contact_phone"]
    if contact_phone:
        is_valid, contact_phone, error = security_utils.validate_phone(contact_phone)
        if not is_valid:
            return jsonify({"error": _(error)}), 400

    kanton = fields["kanton"].upper()
    if kanton and kanton not in SWISS_CANTONS:
        return jsonify(error=_("Wählen Sie einen Kanton aus der Liste.")), 400

    population = None
    pop_raw = data.get("population")
    if pop_raw not in (None, ""):
        try:
            if type(pop_raw) not in (str, int):
                raise ValueError
            population = int(pop_raw)
            if not -(2**31) <= population < 2**31:
                raise ValueError
        except ValueError:
            return jsonify(error=_("Bitte geben Sie eine gültige Zahl ein.")), 400

    if db.get_utility_client_by_email(contact_email):
        return _registration_success()

    client_id = str(uuid.uuid4())

    saved = db.save_utility_client(
        client_id=client_id,
        company_name=company_name,
        contact_email=contact_email,
        contact_name=fields["contact_name"],
        contact_phone=contact_phone,
        vnb_name=fields["vnb_name"],
        population=population,
        kanton=kanton,
        preferred_locale=select_locale(),
    )
    if not saved:
        return jsonify(
            {
                "error": _(
                    "Wir konnten die Registrierung nicht speichern. "
                    "Bitte versuchen Sie es später erneut."
                )
            }
        ), 503

    db.track_event(
        "utility_registered",
        None,
        {"client_id": client_id, "company": company_name, "kanton": kanton},
    )

    _send_magic_link(client_id, contact_email)
    return _registration_success()


def _registration_success():
    if request.is_json:
        return _login_request_success()
    return redirect(url_for("utility.login_page", registered=1))


# --- Login (Magic Link) ---


@utility_bp.route("/login", methods=["GET"])
def login_page():
    registered = request.args.get("registered")
    return render_template(
        "utility/login.html",
        registration_message=_login_request_message() if registered else None,
        site_url=_site_url(),
        tenant=getattr(g, "tenant", {}),
    )


@utility_bp.route("/access/<token>")
def login_access(token):
    client_id = access_token.consume(access_token.UTILITY, db, token)
    client = db.get_utility_client(client_id) if client_id else None
    if not client:
        return render_template(
            "utility/login.html",
            error=_("Ungültiger oder abgelaufener Login-Link."),
            site_url=_site_url(),
            tenant=getattr(g, "tenant", {}),
        )
    locale = normalize_locale(session.get("locale"))
    session.clear()
    if locale:
        session["locale"] = locale
    session["utility_client_id"] = client_id
    session.permanent = True
    if client["status"] == "pending":
        db.update_utility_client_status(client_id, "active")
    return redirect(url_for("utility.dashboard"))


@utility_bp.route("/login", methods=["POST"])
@limiter.limit("5 per minute", override_defaults=False)
def login_submit():
    data = request.get_json(silent=True) or request.form
    email = (data.get("email") or "").strip()

    is_valid, normalized, error = security_utils.validate_email_address(email)
    if not is_valid:
        return jsonify({"error": _(error)}), 400

    client = db.get_utility_client_by_email(normalized)
    if client:
        _send_magic_link(client["client_id"], normalized)
    return _login_request_success()


def _login_request_success():
    return jsonify(success=True, message=_login_request_message())


def _login_request_message():
    return _(
        "Falls ein Konto zu dieser Adresse gehört und wir einen Login-Link senden "
        "können, erhalten Sie eine E-Mail. Fordern Sie den Login-Link später erneut an, "
        "falls keine E-Mail ankommt."
    )


@utility_bp.route("/logout", methods=["POST"])
@require_utility_auth
def logout():
    _require_credential_csrf()
    db.clear_utility_magic_token(g.utility_client["client_id"])
    locale = normalize_locale(session.get("locale"))
    session.clear()
    if locale:
        session["locale"] = locale
    return redirect(url_for("utility.login_page"))


# --- Dashboard ---


@utility_bp.route("/dashboard")
@require_utility_auth
def dashboard():
    return _render_dashboard(g.utility_client)


def _render_dashboard(client, *, credential_error=None):
    """Render private credential controls with one session-bound mutation token."""
    csrf = session.get("utility_api_csrf")
    if (
        not isinstance(csrf, str)
        or not csrf
        or session.get("utility_api_csrf_client_id") != client["client_id"]
    ):
        csrf = secrets.token_urlsafe(32)
        session["utility_api_csrf"] = csrf
        session["utility_api_csrf_client_id"] = client["client_id"]
    return render_template(
        "utility/dashboard.html",
        client=client,
        credential_csrf=csrf,
        credential_error=credential_error,
        site_url=_site_url(),
        tenant=getattr(g, "tenant", {}),
    )


def _require_credential_csrf():
    """Reject credential writes without proof from this authenticated session."""
    expected = session.get("utility_api_csrf")
    supplied = request.headers.get("X-CSRF-Token") or request.form.get("csrf_token", "")
    if (
        not isinstance(expected, str)
        or not expected
        or session.get("utility_api_csrf_client_id") != g.utility_client["client_id"]
        or not hmac.compare_digest(expected.encode("utf-8"), supplied.encode("utf-8"))
    ):
        abort(403)


# --- API Key Management ---


@utility_bp.route("/api-key", methods=["POST"])
@require_utility_auth
def generate_api_key():
    """Generate a new API key for the utility client."""
    _require_credential_csrf()
    client = g.utility_client
    raw_key = f"oleg_{secrets.token_urlsafe(32)}"
    key_hash = hashlib.sha256(raw_key.encode()).hexdigest()

    if not db.update_utility_client_api_key(client["client_id"], key_hash):
        return (
            jsonify(error=_("Der API-Schlüssel konnte nicht geändert werden.")),
            503,
        )
    db.track_event(
        "utility_api_key_generated", None, {"client_id": client["client_id"]}
    )

    response = jsonify(
        {
            "success": True,
            "api_key": raw_key,
            "message": _(
                "API-Schlüssel generiert. Bitte sicher aufbewahren, er wird nur einmal angezeigt."
            ),
        }
    )

    response.headers["Cache-Control"] = "no-store"
    return response


@utility_bp.post("/api-key/revoke")
@require_utility_auth
def revoke_api_key():
    """Revoke only the signed-in utility client's credential."""
    _require_credential_csrf()
    client = g.utility_client
    if not db.update_utility_client_api_key(client["client_id"], None):
        return _render_dashboard(
            client,
            credential_error=_("Der API-Schlüssel konnte nicht geändert werden."),
        ), 503
    db.track_event("utility_api_key_revoked", None, {"client_id": client["client_id"]})
    return redirect(url_for("utility.dashboard"))


# --- Settings ---


# --- Admin: list all utility clients ---


@utility_bp.route("/settings", methods=["GET", "POST"])
@require_utility_auth
def settings_page():
    client = g.utility_client
    csrf_token = session.get("utility_settings_csrf")
    if request.method == "POST":
        supplied = request.form.get("csrf_token", "")
        if (
            not isinstance(csrf_token, str)
            or not csrf_token
            or not hmac.compare_digest(
                csrf_token.encode("utf-8"), supplied.encode("utf-8")
            )
        ):
            abort(403)
        selected = normalize_locale(request.form.get("preferred_locale"))
        if selected is None:
            abort(400)
        if not db.update_utility_client_locale(client["client_id"], selected):
            abort(503)
        session["locale"] = selected
        return redirect(url_for("utility.settings_page"))
    if not isinstance(csrf_token, str) or not csrf_token:
        csrf_token = secrets.token_urlsafe(32)
        session["utility_settings_csrf"] = csrf_token
    return render_template(
        "utility/settings.html",
        csrf_token=csrf_token,
        client=client,
        site_url=_site_url(),
        tenant=getattr(g, "tenant", {}),
    )


@utility_bp.route("/admin/clients")
def admin_clients():
    admin_token = os.getenv("ADMIN_TOKEN", "").strip()
    if not admin_token:
        return jsonify({"error": "not found"}), 404
    # Header only: a ?token= query string would be written to the access log.
    token = request.headers.get("X-Admin-Token") or ""
    if not hmac.compare_digest(token.encode("utf-8"), admin_token.encode("utf-8")):
        return jsonify({"error": "forbidden"}), 403

    status_filter = request.args.get("status")
    clients = db.get_all_utility_clients(status=status_filter)
    stats = db.get_utility_client_stats()
    return jsonify({"clients": clients, "stats": stats})


# --- Helpers ---


def _send_magic_link(client_id: str, email: str):
    """Generate and send a magic login link."""
    try:
        with RecipientMailAttempt() as attempt:
            if not attempt.reserve(email):
                return False

            token = access_token.issue(
                access_token.UTILITY, db, client_id, ttl_seconds=MAGIC_LINK_TTL
            )
            if not token:
                return False

            locale = recipient_locale(
                db.get_utility_client(client_id), email, email_field="contact_email"
            )
            login_url = localized_url(
                access_token.access_url(access_token.UTILITY, _site_url(), token),
                locale=locale,
            )
            subject = gettext("OpenLEG: Ihr Login-Link", locale=locale)
            body = gettext(
                "Guten Tag,\n\nKlicken Sie auf den folgenden Link, um sich bei OpenLEG anzumelden:\n\n"
                "%(url)s\n\nDieser Link ist %(minutes)s Minuten gültig.\n\nIhr OpenLEG-Team",
                locale=locale,
                url=login_url,
                minutes=MAGIC_LINK_TTL // 60,
            )
            attempt.send(send_email, email, subject, body)
            logger.info(f"[UTILITY] Magic link sent to {email}")
    except Exception:
        logger.exception("Failed to prepare or send utility access email")
