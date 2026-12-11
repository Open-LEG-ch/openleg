# SPDX-License-Identifier: AGPL-3.0-or-later
"""
OpenLEG Utility Portal Blueprint.
Self-service portal for energy utilities (VNB/EVU) to manage their LEG platform.
Routes: /utility/*
"""

import hmac
import logging
import os
import re
import secrets
import uuid
from functools import wraps

import psycopg2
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
import public_mail
import security_utils
import utility_intake
from cantons import SWISS_CANTONS
from i18n import gettext as _
from i18n import select_locale
from locale_policy import normalize_locale
from security_extensions import limiter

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

    public_mail.enqueue(
        "utility_registration",
        contact_email,
        locale=select_locale(),
        client_id=str(uuid.uuid4()),
        company_name=company_name,
        contact_name=fields["contact_name"],
        contact_phone=contact_phone,
        vnb_name=fields["vnb_name"],
        population=population,
        kanton=kanton,
    )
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

    public_mail.enqueue("utility_access", normalized)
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
    try:
        credentials = _own_credentials(client)
    except psycopg2.Error:
        credentials = None
    return render_template(
        "utility/dashboard.html",
        client=client,
        credentials=credentials,
        intake_base_url=_site_url() + "/api/utility/v1/territories",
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


# --- Metering intake credentials ---


def _own_credentials(client):
    return [
        utility_intake.public_credential(row)
        for row in db.list_utility_intake_credentials(client["client_id"])
    ]


@utility_bp.post("/intake-credentials/<key_id>/rotate")
@require_utility_auth
def rotate_intake_credential(key_id):
    """Replace one own credential; the new secret is shown once."""
    _require_credential_csrf()
    client = g.utility_client
    token, new_key_id, digest = utility_intake.new_token()
    try:
        row = db.rotate_utility_intake_credential(
            key_id,
            client_id=client["client_id"],
            new_key_id=new_key_id,
            new_secret_hash=digest,
            actor="utility:" + client["client_id"],
        )
    except psycopg2.Error:
        return jsonify(error=_("Der Zugang konnte nicht geändert werden.")), 503
    if row is None:
        return jsonify(error=_("Dieser Zugang ist nicht aktiv.")), 404
    logger.info(
        "[UTILITY_INTAKE] rotated key_id=%s to key_id=%s", key_id, row["key_id"]
    )
    response = jsonify(
        success=True,
        token=token,
        credential=utility_intake.public_credential(row),
        rotate_url=url_for("utility.rotate_intake_credential", key_id=row["key_id"]),
        revoke_url=url_for("utility.revoke_intake_credential", key_id=row["key_id"]),
        message=_(
            "Neuer Zugang erstellt. Speichern Sie ihn sicher, er wird nur einmal angezeigt."
        ),
    )
    response.headers["Cache-Control"] = "no-store"
    return response


@utility_bp.post("/intake-credentials/<key_id>/revoke")
@require_utility_auth
def revoke_intake_credential(key_id):
    """Revoke only a credential of the signed-in utility client."""
    _require_credential_csrf()
    client = g.utility_client
    try:
        row = db.revoke_utility_intake_credential(
            key_id,
            revoked_by="utility:" + client["client_id"],
            client_id=client["client_id"],
        )
    except psycopg2.Error:
        return _render_dashboard(
            client,
            credential_error=_("Der Zugang konnte nicht geändert werden."),
        ), 503
    if row is None:
        abort(404)
    logger.info("[UTILITY_INTAKE] revoked key_id=%s", key_id)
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
