# SPDX-License-Identifier: AGPL-3.0-or-later
import hmac
import logging
import os
import secrets
import threading
from functools import partial
from urllib.parse import urljoin, urlparse

from dotenv import load_dotenv
from flask import (
    Blueprint,
    Response,
    abort,
    current_app,
    g,
    jsonify,
    redirect,
    render_template,
    request,
    send_from_directory,
    session,
)
from flask_talisman import Talisman
from werkzeug.middleware.proxy_fix import ProxyFix

import access_token  # noqa: F401
import app_config
import clustering_run
import dashboard as dashboard_module  # noqa: F401
import dashboard_routes
import data_enricher
import database as db
import email_automation  # noqa: F401
import formation_guide
import formation_wizard
import homepage_view_model
import i18n
import interest_confirmation
import interest_intake
import private_http
import registration
import release_identity
import release_mode
import robots_policy
import security_utils
import site_release
import tenant as tenant_module
import verein_commands
from admin import admin_bp, require_admin
from advisory_routes import advisory_bp
from api_public import public_api_bp
from cron import cron_bp
from email_localization import gettext, recipient_locale
from email_utils import send_email
from equipment_routes import equipment_bp
from health import health_bp
from i18n import gettext as _
from i18n import localized_url
from leg_registry import registry_api_bp
from locale_policy import resolve_locale
from municipality import municipality_bp, pilot_bp
from neighbor_view import collect_building_locations, find_provisional_matches
from oauth_server import init_oauth
from operator_api import operator_api_bp
from rangliste import rangliste_bp
from registration import CONSENT_VERSION, parse_consents  # noqa: F401
from security_extensions import (
    RATE_LIMIT_RETRY_AFTER_SECONDS,
    RecipientMailAttempt,
    limiter,
)
from security_utils import log_security_event
from self_host import self_host_bp
from site_search_routes import site_search_bp
from telemetry_routes import telemetry_bp
from translation_markers import gettext_noop
from utility_portal import utility_bp
from verein_event_routes import events_bp
from verein_finance_routes import finance_bp
from verein_payment_routes import payments_bp
from verein_routes import verein_bp

logger = logging.getLogger(__name__)

# --- App routes ---
main_bp = Blueprint("main", __name__)

LEG_FORMATION_FAQS = (
    {
        "question": gettext_noop("Brauchen die Teilnehmenden eigene Smart Meter?"),
        "answer": (
            gettext_noop(
                "Nein. Vorhandene gesetzeskonforme Smart Meter des "
                "Verteilnetzbetreibers werden weiterverwendet. Fehlende erforderliche "
                "Geräte installiert der Verteilnetzbetreiber nach einem gültigen Antrag. "
                "Regulierte Messtarife können weiterhin anfallen."
            )
        ),
    },
    {
        "question": gettext_noop(
            "Kann eine LEG mehrere Gemeinden oder VNB-Gebiete umfassen?"
        ),
        "answer": (
            gettext_noop(
                "Nein. Eine LEG bleibt innerhalb einer politischen Gemeinde und im "
                "Netzgebiet eines Verteilnetzbetreibers. Für mehrere Gemeinden oder "
                "VNB-Gebiete braucht es separate lokale LEGs."
            )
        ),
    },
    {
        "question": gettext_noop("Wer ist für die Abrechnung zuständig?"),
        "answer": (
            gettext_noop(
                "Der Verteilnetzbetreiber rechnet Netznutzung und Messung ab, bei "
                "Teilnehmenden in der Grundversorgung auch den übrigen Strombezug. Die "
                "LEG oder ihr Dienstleister rechnet den innerhalb der Gemeinschaft "
                "ausgetauschten Strom ab."
            )
        ),
    },
    {
        "question": gettext_noop(
            "Darf ich OpenLEG installieren, anpassen oder forken?"
        ),
        "answer": (
            gettext_noop(
                "Ja. Unter der Lizenz AGPL-3.0-or-later dürfen Sie OpenLEG "
                "installieren, nutzen und anpassen. Auch ein Fork ist erlaubt. "
                "Wenn Sie eine veränderte Version über ein Netzwerk anbieten, müssen "
                "Sie den Nutzenden den entsprechenden Quellcode zugänglich machen. "
                "Das ist eine praktische Zusammenfassung und keine Rechtsberatung."
            )
        ),
        "links": (
            {
                "label": gettext_noop("Lizenz lesen"),
                "href": "https://github.com/Open-LEG-ch/openleg/blob/main/LICENSE",
            },
            {
                "label": gettext_noop("Repository öffnen"),
                "href": "https://github.com/Open-LEG-ch/openleg",
            },
            {
                "label": gettext_noop("Anleitung zum eigenen Betrieb"),
                "href": "/self-host",
            },
        ),
    },
    {
        "question": gettext_noop(
            "Ist OpenLEG an einen bestimmten Netzbetreiber gebunden?"
        ),
        "answer": (
            gettext_noop(
                "OpenLEG ist ohne Bindung an einen bestimmten VNB konzipiert. "
                "Noch ist nicht jede VNB-Anbindung fertig umgesetzt. Anmeldung und "
                "Datenlieferung müssen pro VNB konfiguriert werden."
            )
        ),
    },
    {
        "question": gettext_noop("Kann OpenLEG unsere Gruppe persönlich unterstützen?"),
        "answer": (
            gettext_noop(
                "Vorträge, Workshops und Projektunterstützung bieten wir nach "
                "vorgängiger Vereinbarung gegen Honorar an."
            )
        ),
        "contact_label": gettext_noop("Unterstützung anfragen"),
    },
)


@main_bp.app_errorhandler(429)
def handle_rate_limit(_error):
    if request.path.startswith("/api/operator/v1/"):
        from operator_api import _error as operator_error

        response = operator_error("Rate limit exceeded", 429)
        response.headers["Retry-After"] = str(RATE_LIMIT_RETRY_AFTER_SECONDS)
        return response
    return (
        jsonify(
            {
                "error": (
                    _(
                        "Zu viele Anfragen. Bitte warten Sie eine Minute und "
                        "versuchen Sie es erneut."
                    )
                ),
                "retry_after_seconds": RATE_LIMIT_RETRY_AFTER_SECONDS,
            }
        ),
        429,
        {"Retry-After": str(RATE_LIMIT_RETRY_AFTER_SECONDS)},
    )


def render_city_template(template_name, **kwargs):
    """Render the canonical template with tenant context."""
    tenant = getattr(g, "tenant", tenant_module.DEFAULT_TENANT)
    kwargs.setdefault("tenant", tenant)
    kwargs.setdefault("site_url", current_app.config["SITE_URL"])
    kwargs.setdefault(
        "ga4_id", tenant.get("ga4_id") or os.getenv("GA4_MEASUREMENT_ID", "")
    )
    return render_template(template_name, **kwargs)


@main_bp.after_app_request
def apply_basic_security_headers(response):
    response.headers["X-Content-Type-Options"] = "nosniff"
    return private_http.apply_private_response_headers(response)


def _tenant_name():
    try:
        return getattr(g, "tenant", {}).get("platform_name", "OpenLEG")
    except RuntimeError:
        return "OpenLEG"


def send_activity_notification(activity_type, details):
    name = _tenant_name()
    subject = f"{name}: {activity_type}"
    message_body = (
        f"Neue Aktivität auf {name}:\n\nTyp: {activity_type}\n\nDetails:\n{details}"
    )
    send_email(current_app.config["ADMIN_EMAIL"], subject, message_body)


def send_confirmation_email(
    email,
    verification_url,
    building_id=None,
    address=None,
    *,
    presentation=None,
    mail_attempt=None,
):
    with mail_attempt or RecipientMailAttempt() as attempt:
        profile = db.get_building(building_id) if building_id else None
        locale = recipient_locale(profile, email)
        verification_url = localized_url(verification_url, locale)
        if presentation is None:
            try:
                presentation = getattr(g, "tenant", {})
            except RuntimeError:
                presentation = {}
        name = presentation.get("platform_name", "OpenLEG")
        city = presentation.get("city_name", "Zürich")
        subject = gettext(
            "%(platform_name)s: Interessenmeldung bestätigen",
            platform_name=name,
            locale=locale,
        )
        message_body = gettext(
            "Bestätigen Sie Ihre Interessenmeldung für eine Lokale "
            "Elektrizitätsgemeinschaft (LEG) in %(city_name)s:\n\n"
            "%(verification_url)s\n\n"
            "Erst danach wird Ihre Anmeldung anonym gezählt. Wir informieren Sie, "
            "wenn weitere bestätigte Interessierte aus derselben Gemeinde dazukommen.\n\n"
            "Falls Sie sich nicht angemeldet haben, ignorieren Sie diese E-Mail.\n\n"
            "Ihr %(platform_name)s-Team",
            city_name=city,
            verification_url=verification_url,
            platform_name=name,
            locale=locale,
        )
        attempt.send(send_email, email, subject, message_body)


def run_full_ml_task(new_building_id=None, city_id=None):
    """Thin adapter: trigger one clustering run in the background.

    All clustering decisions live in clustering_run; Flask only wires the call.
    """
    logger.info("[ML] Starting background clustering...")
    return clustering_run.run_clustering(
        new_building_id=new_building_id, city_id=city_id
    )


# ===========================
# Routes
# ===========================


@main_bp.route("/")
def index():
    if session.get("dashboard_building_id"):
        return redirect("/dashboard")
    if session.get("municipality_id"):
        return redirect("/gemeinde/dashboard")
    territory = (
        g.tenant.get("territory", "zurich") if hasattr(g, "tenant") else "zurich"
    )
    model = homepage_view_model.build_homepage_view_model(
        territory, referral_code=request.args.get("ref", "")
    )
    return render_city_template(
        "index.html",
        user_count=model["stats"]["registered_buildings"],
        referral_code=model["referral"]["code"],
        referrer_street=model["referral"]["street"],
        ranking_best=model["ranking"]["best"],
        ranking_worst=model["ranking"]["needs_action"],
        ranking_total=model["ranking"]["total"],
    )


@main_bp.route("/login")
def login():
    return render_city_template("role_access.html")


@main_bp.route("/how-it-works")
def how_it_works():
    if current_app.config.get("SITE_RELEASE_ENABLED") is True:
        return render_city_template("release/how_it_works.html")
    return render_city_template("how-it-works.html")


@main_bp.route("/fuer-bewohner")
def fuer_bewohner():
    return render_city_template("fuer_bewohner.html")


@main_bp.route("/fuer-gemeinden")
def fuer_gemeinden():
    return render_city_template("fuer_gemeinden.html")


@main_bp.route("/open-source")
def open_source():
    return render_city_template("open_source.html")


@main_bp.route("/leg-gruenden")
def leg_gruenden():
    return render_city_template(
        "leg_gruenden.html", **formation_guide.build_guide_context()
    )


@main_bp.route("/leg-kalkulator")
def leg_kalkulator():
    return render_city_template("leg_kalkulator.html")


@main_bp.get("/leg-check")
def leg_check():
    """Show public municipality data without claiming network eligibility."""
    q = request.args.get("q", "").strip()[:200]
    matches = db.search_municipality_profiles(q) if q else []
    exact = [p for p in matches if p["name"].casefold() == q.casefold()]
    profile = exact[0] if len(exact) == 1 else None
    if "bfs" in request.args:
        bfs = request.args.get("bfs", type=int)
        profile = next((p for p in matches if p.get("bfs_number") == bfs), None)
        if bfs is None or profile is None:
            abort(400)
    if profile is None and len(matches) == 1:
        profile = matches[0]
    operators = []
    entries = []
    registry_unavailable = False
    if profile:
        tariffs = db.get_elcom_tariffs(profile["bfs_number"])
        operators = sorted(
            {t["operator_name"] for t in tariffs if t.get("operator_name")}
        )
        if current_app.config.get("SITE_RELEASE_ENABLED") is True:
            try:
                entries = db.read_public_registry(
                    filters={"bfs_number": profile["bfs_number"]}
                )["entries"]
            except db.PublicRegistryUnavailable:
                registry_unavailable = True
        else:
            entries = db.list_registry_entries(bfs_number=profile["bfs_number"])
    return render_city_template(
        "leg_verzeichnis/leg_check.html",
        canonical_path="/leg-check",
        q=q,
        profile=profile,
        matches=matches,
        operators=operators,
        entries=entries,
        registry_unavailable=registry_unavailable,
    ), 503 if registry_unavailable else 200


@main_bp.route("/pricing")
def pricing():
    return render_city_template(
        "release/pricing.html"
        if current_app.config.get("SITE_RELEASE_ENABLED") is True
        else "pricing.html"
    )


@main_bp.route("/impressum")
def impressum():
    return render_city_template("impressum.html")


@main_bp.route("/datenschutz")
def datenschutz():
    return render_city_template("datenschutz.html")


@main_bp.route("/robots.txt")
def robots_txt():
    body = robots_policy.robots_txt(current_app.config["SITE_URL"])
    return Response(body, mimetype="text/plain")


@main_bp.route("/llms.txt")
def llms_txt():
    tenant = getattr(g, "tenant", tenant_module.DEFAULT_TENANT)
    response = Response(
        render_template(
            "llms.txt",
            site_url=current_app.config["SITE_URL"],
            contact_email=tenant.get("contact_email", "hallo@openleg.ch"),
        ),
        mimetype="text/plain",
    )
    response.headers["Content-Language"] = i18n.select_locale().replace("_", "-")
    response.vary.add("Cookie")
    return response


@main_bp.route("/sitemap.xml")
def sitemap_xml():
    from datetime import datetime
    from zoneinfo import ZoneInfo

    current_date = datetime.now(ZoneInfo("Europe/Zurich")).date().isoformat()
    pages = [
        ("/", "1.0", "daily", current_date),
        ("/how-it-works", "0.8", "weekly", current_date),
        ("/fuer-bewohner", "0.9", "weekly", current_date),
        ("/fuer-gemeinden", "0.8", "weekly", current_date),
        ("/leg-gruenden", "0.9", "weekly", current_date),
        ("/leg-kalkulator", "0.9", "weekly", current_date),
        ("/pricing", "0.7", "monthly", current_date),
        ("/open-source", "0.8", "weekly", current_date),
        ("/self-host", "0.8", "weekly", current_date),
        ("/rangliste", "0.9", "daily", current_date),
        ("/rangliste/fortschritte", "0.8", "daily", current_date),
        ("/rangliste/vergleich", "0.7", "weekly", current_date),
        ("/rangliste/methodik", "0.6", "monthly", current_date),
        ("/api/v1/docs", "0.8", "weekly", current_date),
        ("/gemeinde/onboarding", "0.9", "weekly", current_date),
        ("/impressum", "0.3", "yearly", "2026-01-01"),
        ("/datenschutz", "0.3", "yearly", "2026-01-01"),
    ]
    if current_app.config.get("SITE_RELEASE_ENABLED") is True:
        if current_app.config.get("SITE_TRANSLATIONS_APPROVED") is not True:
            pages = []
        else:
            paths = (
                "/software",
                "/wissen",
                "/wissen/strommodelle",
                "/wissen/glossar",
                "/dokumente",
                "/community",
                "/mitmachen",
                "/kontakt",
                "/verein",
                "/verein/finanzen",
                "/verein/spenden",
                "/veranstaltungen",
                "/leg-verzeichnis",
                "/leg-check",
            )
            pages.extend((path, "0.7", "monthly", current_date) for path in paths)
            pages = [
                (i18n.public_language_url(path, locale), priority, freq, lastmod)
                for path, priority, freq, lastmod in pages
                for locale in i18n.supported_locales()
            ]
    xml = render_template(
        "sitemap.xml", site_url=current_app.config["SITE_URL"], pages=pages
    )
    return Response(xml, mimetype="application/xml")


@main_bp.route("/favicon.ico")
def favicon():
    # Browsers and crawlers request /favicon.ico directly, so it must match the
    # icon the page head declares for the active site design.
    folder = current_app.static_folder
    if current_app.config.get("SITE_RELEASE_ENABLED") is True:
        folder = os.path.join(folder, "images", "release")
    return send_from_directory(
        folder, "favicon.ico", mimetype="image/vnd.microsoft.icon"
    )


## Health endpoints registered via health_bp


# --- Address API ---
@main_bp.route("/api/suggest_addresses")
@limiter.limit("30 per minute")
def api_suggest_addresses():
    query = request.args.get("q", "").strip()
    query = security_utils.sanitize_string(query, max_length=100)
    limit = 15 if len(query) < 5 else 10
    plz_ranges = g.tenant.get("plz_ranges") if hasattr(g, "tenant") else None
    outcome = data_enricher.resolve_address_suggestions(
        query, limit=limit, plz_ranges=plz_ranges
    )
    return jsonify({"suggestions": data_enricher.public_address_suggestions(outcome)})


# --- Check Potential ---
@main_bp.route("/api/check_potential", methods=["POST"])
@limiter.limit("10 per minute")
def api_check_potential():
    try:
        is_valid_size, size_error = security_utils.check_request_size(request)
        if not is_valid_size:
            return jsonify({"error": _(size_error)}), 413
        if not request.json:
            return jsonify({"error": _("Keine Daten empfangen.")}), 400
        address = request.json.get("address", "").strip()
        is_valid, sanitized_address, error_msg = security_utils.validate_address(
            address
        )
        if not is_valid:
            return jsonify({"error": _(error_msg)}), 400
        address = sanitized_address

        outcome = data_enricher.resolve_address_profile(address)

        if outcome.source != "live":
            return (
                jsonify(
                    {
                        "error": _("Adresse konnte nicht eindeutig geprüft werden."),
                        "can_register_interest": True,
                        "reason": outcome.live_status,
                    }
                ),
                422,
            )
        if not outcome.estimates:
            return jsonify({"error": _("Adresse konnte nicht analysiert werden.")}), 404

        cluster_info = find_provisional_matches(outcome.estimates)
        if not cluster_info:
            return jsonify(
                {
                    "potential": False,
                    "message": _("Keine direkten Partner gefunden."),
                    "profile_summary": outcome.estimates,
                }
            )
        return jsonify(
            {
                "potential": True,
                "message": _("Partner gefunden!"),
                "cluster_info": cluster_info,
                "profile_summary": outcome.estimates,
            }
        )
    except Exception:
        current_app.logger.exception("Unhandled error in /api/check_potential")
        return jsonify(
            {"error": _("Server-Fehler. Bitte später erneut versuchen.")}
        ), 500


# --- Registration ---
def _registration_response(user_type):
    if not request.json:
        return jsonify({"error": _("Keine Daten empfangen.")}), 400
    is_valid_size, size_error = security_utils.check_request_size(request)
    if not is_valid_size:
        return jsonify({"error": _(size_error)}), 413

    tenant = getattr(g, "tenant", None) or {}
    city_id = tenant.get("territory", "zurich")
    deps = registration.RegistrationDeps(
        db=db,
        security=security_utils,
        app_base_url=current_app.config["APP_BASE_URL"],
        thread=threading.Thread,
        send_confirmation_email=partial(
            send_confirmation_email,
            presentation={
                key: tenant.get(key, fallback)
                for key, fallback in (
                    ("platform_name", "OpenLEG"),
                    ("city_name", "Zürich"),
                )
            },
        ),
        find_provisional_matches=find_provisional_matches,
        collect_building_locations=collect_building_locations,
    )
    try:
        payload = registration.register(
            request.json, city_id=city_id, user_type=user_type, deps=deps
        )
    except registration.RegistrationError as error:
        return jsonify({"error": _(error.message)}), error.status
    payload["message"] = _(
        "Falls wir eine E-Mail an diese Adresse senden können, erhalten Sie einen "
        "Bestätigungslink. Versuchen Sie es später erneut, falls keine E-Mail ankommt."
    )
    return jsonify(payload)


@main_bp.route("/api/register_anonymous", methods=["POST"])
@limiter.limit("5 per minute")
def api_register_anonymous():
    return _registration_response("anonymous")


@main_bp.route("/api/register_full", methods=["POST"])
@limiter.limit("5 per minute")
def api_register_full():
    return _registration_response("registered")


@main_bp.route("/api/register_interest", methods=["POST"])
@limiter.limit("5 per minute")
def api_register_interest():
    is_valid_size, size_error = security_utils.check_request_size(request)
    if not is_valid_size:
        return jsonify({"error": _(size_error)}), 413
    if not request.json:
        return jsonify({"error": _("Keine Daten empfangen.")}), 400
    try:
        with RecipientMailAttempt() as attempt:
            result = interest_intake.submit(
                request.json,
                db=db,
                security=security_utils,
                base_url=current_app.config["APP_BASE_URL"],
                reserve_confirmation_email=attempt.reserve,
                send_email=partial(attempt.send, send_email),
            )
    except interest_intake.InterestIntakeError as error:
        return jsonify({"error": _(error.message)}), 400
    message = result["message"]
    return jsonify({**result, "message": _(message)}), 202


@main_bp.route("/confirm/<token>")
@limiter.limit("10 per minute")
def confirm_interest(token):
    try:
        token = security_utils.validate_uuid(token)
    except ValueError:
        abort(404)
    result = interest_confirmation.confirm_building(
        token,
        db=db,
        base_url=current_app.config["APP_BASE_URL"],
        run_clustering=run_full_ml_task,
    )
    if result.status == "conflict":
        abort(409)
    if result.status == "invalid":
        abort(404)
    return render_city_template(
        "interest_confirmed.html", municipality_name=result.municipality_name
    )


@main_bp.route("/interest/confirm/<token>")
@limiter.limit("10 per minute")
def confirm_coverage_interest(token):
    if not isinstance(token, str) or len(token) > 128:
        abort(404)
    result = interest_confirmation.confirm_coverage(
        token, db=db, base_url=current_app.config["APP_BASE_URL"]
    )
    if result.status == "invalid":
        abort(404)
    return render_city_template(
        "interest_confirmed.html", municipality_name=result.municipality_name
    )


# --- Meter Data Upload ---
@main_bp.route("/api/meter-data/upload", methods=["POST"])
@limiter.limit("10 per minute")
def api_meter_data_upload():
    import meter_data

    building_id = dashboard_routes._require_dashboard_session()
    dashboard_routes._require_dashboard_csrf()
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        abort(400)
    csv_content = data.get("csv_content", "")

    try:
        tier = int(data.get("tier", 1))
        if tier not in (1, 2, 3):
            raise ValueError
    except (TypeError, ValueError):
        return jsonify({"error": _("tier muss 1, 2 oder 3 sein.")}), 400

    if not building_id or not csv_content:
        return jsonify({"error": _("building_id und csv_content erforderlich.")}), 400

    try:
        # Verify building exists
        building = db.get_building(building_id)
        if not building:
            return jsonify({"error": _("Gebäude nicht gefunden.")}), 404

        if data.get("consent_confirmed") is True and not db.save_data_consent(
            building_id,
            tier=tier,
            share_municipality=True,
            share_research=(tier >= 2),
            share_providers=(tier >= 3),
        ):
            return jsonify(
                {"error": _("Server-Fehler beim Verarbeiten der Messdaten.")}
            ), 503

        return jsonify(meter_data.ingest_file(building_id, csv_content))
    except Exception:
        current_app.logger.exception("Unhandled error in /api/meter-data/upload")
        return jsonify(
            {"error": _("Server-Fehler beim Verarbeiten der Messdaten.")}
        ), 500


@main_bp.route("/meter-upload")
def meter_upload_page():
    dashboard_routes._require_dashboard_session()
    return render_city_template(
        "meter_upload.html", csrf_token=dashboard_routes._dashboard_csrf_token()
    )


# --- Unsubscribe ---
def _send_deletion_confirmation(email):
    matches = [
        match
        for match in db.get_building_by_email(email) or []
        if match.get("building_id")
    ]
    try:
        with RecipientMailAttempt() as attempt:
            if matches and not attempt.reserve(email):
                return

            tokens = []
            for match in matches:
                token = security_utils.generate_uuid()
                if db.save_token(
                    token, match["building_id"], "unsubscribe", ttl_seconds=3600
                ):
                    tokens.append(token)
            tokens.extend(
                db.create_coverage_deletion_tokens(
                    email, reserve_mail=None if matches else attempt.reserve
                )
            )
            if not tokens:
                return

            urls_by_locale = {}
            base_url = current_app.config["APP_BASE_URL"].rstrip("/")
            for token in tokens:
                locale = resolve_locale(db.get_deletion_recipient_locale(token, email))
                urls_by_locale.setdefault(locale, []).append(
                    localized_url(f"{base_url}/unsubscribe/{token}", locale)
                )
            attempt.send(
                send_email,
                email,
                " / ".join(
                    gettext("OpenLEG: Löschung bestätigen", locale=locale)
                    for locale in urls_by_locale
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
                    for locale, urls in urls_by_locale.items()
                ),
            )
    except Exception:
        current_app.logger.exception(
            "Failed to prepare or send profile deletion confirmation"
        )


@main_bp.route("/unsubscribe", methods=["GET", "POST"])
@limiter.limit("5 per minute")
def unsubscribe_page():
    status = None
    message = None
    email_value = ""

    if request.method == "POST":
        email_value = (request.form.get("email") or "").strip()
        is_valid_email, normalized_email, email_error = (
            security_utils.validate_email_address(email_value)
        )
        if not is_valid_email:
            status = "error"
            message = _(email_error)
        else:
            _send_deletion_confirmation(normalized_email)
            email_value = ""
            status = "success"
            message = _(
                "Falls die Adresse berechtigt ist und wir eine E-Mail senden können, "
                "erhalten Sie einen Link. Falls keine E-Mail ankommt, versuchen Sie es "
                "in einer Stunde erneut."
            )

    return render_city_template(
        "unsubscribe.html", status=status, message=message, email=email_value
    )


@main_bp.route("/unsubscribe/<token>", methods=["GET", "POST"])
@limiter.limit("10 per minute")
def unsubscribe_token(token):
    try:
        token_uuid = security_utils.validate_uuid(token)
    except ValueError:
        abort(404)

    token_info = db.get_token(token_uuid)
    if not token_info or token_info.get("token_type") != "unsubscribe":
        abort(404)

    if request.method != "POST":
        return render_template(
            "unsubscribe.html",
            status=None,
            message=None,
            email="",
            confirm_deletion=True,
        )

    prepare_deletion = current_app.extensions.get("before_profile_deletion_commit")
    try:
        deleted = (
            db.confirm_profile_deletion(token_uuid, before_commit=prepare_deletion)
            if prepare_deletion is not None
            else db.confirm_profile_deletion(token_uuid)
        )
    except db.ProfileDeletionPreparationError as error:
        category = "unexpected"
        if isinstance(error.__cause__, OSError):
            category = "storage_unavailable"
        elif isinstance(error.__cause__, RuntimeError):
            category = "preparation_unavailable"
        current_app.logger.error(
            "profile_deletion_preparation_failed category=%s", category
        )
        abort(503)
    if not deleted:
        return (
            render_template(
                "unsubscribe.html",
                status="error",
                message=_(
                    "Wir haben den mit diesem Link verknüpften Eintrag (Adressprofil oder offene "
                    "Gebietsanfrage) nicht gelöscht. Der Link ist möglicherweise "
                    "abgelaufen. Fordern Sie einen neuen Bestätigungslink an."
                ),
                email="",
            ),
            409,
        )
    return render_template(
        "unsubscribe.html",
        status="success",
        message=_(
            "Der mit diesem Link verknüpfte Eintrag (Adressprofil oder offene "
            "Gebietsanfrage) ist jetzt erfolgreich gelöscht."
        ),
        email="",
    )


@main_bp.route("/registry/verify/<token>", methods=["GET", "POST"])
def verify_registry_entry(token):
    entry = db.get_registry_entry_by_verification_token(token)
    if not entry:
        abort(404)

    csrf_token = session.get("registry_verification_csrf_token")
    if not isinstance(csrf_token, str) or not csrf_token:
        csrf_token = secrets.token_urlsafe(32)
        session["registry_verification_csrf_token"] = csrf_token

    if request.method == "GET":
        return render_template(
            "registry_verify.html", entry=entry, csrf_token=csrf_token
        )

    submitted = request.form.get("csrf_token", "")
    if (
        not isinstance(submitted, str)
        or not submitted.isascii()
        or not hmac.compare_digest(submitted, csrf_token)
    ):
        abort(400)

    db.mark_registry_entry_verified(entry["id"])
    session.pop("registry_verification_csrf_token", None)
    return redirect("/?registry=verified")


# --- Dashboard ---
# Dashboard and LEG HTTP surface is registered from dashboard_routes so app.py
# stays within its line budget.
def _dashboard_send_email(*args, **kwargs):
    return send_email(*args, **kwargs)


dashboard_routes.register_dashboard_routes(
    main_bp,
    send_email=_dashboard_send_email,
    limiter=limiter,
    render_city_template=render_city_template,
)


# --- Referral System ---
@main_bp.route("/api/referral/stats/<building_id>")
def api_referral_stats(building_id):
    building_id = dashboard_routes._require_dashboard_session()
    stats = db.get_referral_stats(building_id)
    referral_code = db.get_referral_code(building_id)
    return jsonify(
        {
            "referral_code": referral_code,
            "referral_link": (
                i18n.localized_url(
                    f"{current_app.config['APP_BASE_URL']}/?ref={referral_code}"
                )
            )
            if referral_code
            else None,
            "total_referrals": stats.get("total_referrals", 0),
        }
    )


@main_bp.route("/api/referral/leaderboard")
def api_referral_leaderboard():
    city_id = g.tenant.get("territory") if hasattr(g, "tenant") else None
    leaderboard = db.get_referral_leaderboard(limit=10, city_id=city_id)
    return jsonify(
        {
            "leaderboard": [
                {"rank": rank, "referral_count": entry["referral_count"]}
                for rank, entry in enumerate(leaderboard, 1)
            ]
        }
    )


@main_bp.route("/api/stats/public")
def api_public_stats():
    city_id = g.tenant.get("territory") if hasattr(g, "tenant") else None
    stats = db.get_stats(city_id=city_id)
    return jsonify(
        {
            "total_users": stats.get("total_buildings", 0),
            "registrations_today": stats.get("registrations_today", 0),
        }
    )


@main_bp.route("/api/stats/live")
def api_live_stats():
    city_id = g.tenant.get("territory", "zurich") if hasattr(g, "tenant") else None
    stats = db.get_stats(city_id=city_id)
    return jsonify(
        {
            "total_registered": stats.get("total_buildings", 0),
            "last_24h": stats.get("registrations_today", 0),
            "clusters_ready": 0,
            "avg_savings_chf": 520,
        }
    )


# --- Savings Calculator ---
@main_bp.route("/api/calculate_savings", methods=["POST"])
def api_calculate_savings():
    data = request.json or {}
    consumption = float(data.get("consumption_kwh", 4500))
    has_solar = bool(data.get("has_solar", False))
    pv_kwp = float(data.get("pv_kwp", 0))
    tenant = getattr(g, "tenant", {})
    solar_yield = tenant.get(
        "solar_kwh_per_kwp", formation_wizard.DEFAULT_SOLAR_KWH_PER_KWP
    )
    result = formation_wizard.calculate_savings_estimate(
        consumption_kwh=consumption,
        pv_kwp=pv_kwp if has_solar else 0,
        community_size=5,
        solar_kwh_per_kwp=solar_yield,
    )
    return jsonify(result)


# --- Formation API ---
@main_bp.route("/api/formation/optimize", methods=["POST"])
def api_formation_optimize():
    """LEG optimization endpoint."""
    building_id = dashboard_routes._require_dashboard_session()
    clusters = formation_wizard.get_formable_clusters(building_id)
    return jsonify(
        {
            "clusters": [
                {
                    "potential_members": cluster["potential_members"],
                    "nearby_buildings": [
                        {"distance": neighbour["distance"]}
                        for neighbour in cluster["nearby_buildings"]
                    ],
                    "radius_meters": cluster["radius_meters"],
                    "ready_to_form": cluster["ready_to_form"],
                }
                for cluster in clusters
            ]
        }
    )


@main_bp.route("/api/formation/financial-model", methods=["POST"])
def api_formation_financial_model():
    """Savings projection for a LEG."""
    data = request.json or {}
    consumption = float(data.get("consumption_kwh", 4500))
    pv_kwp = float(data.get("pv_kwp", 0))
    community_size = int(data.get("community_size", 5))
    solar_kwh = (
        g.tenant.get("solar_kwh_per_kwp", formation_wizard.DEFAULT_SOLAR_KWH_PER_KWP)
        if hasattr(g, "tenant")
        else formation_wizard.DEFAULT_SOLAR_KWH_PER_KWP
    )

    result = formation_wizard.calculate_savings_estimate(
        consumption, pv_kwp, community_size, solar_kwh
    )
    return jsonify(result)


# --- Webhooks ---


@main_bp.route("/webhook/deepsign", methods=["POST"])
def webhook_deepsign():
    """Handle DeepSign e-signature webhook callbacks."""
    import deepsign_integration

    signature = request.headers.get("X-DeepSign-Signature", "")
    if not deepsign_integration.verify_webhook_signature(request.get_data(), signature):
        log_security_event("DEEPSIGN_WEBHOOK_DENIED", "Invalid signature", "WARNING")
        abort(403)
    payload = request.get_json(silent=True) or {}
    result = deepsign_integration.handle_webhook(payload)
    logger.info(
        f"[DEEPSIGN] Webhook: {result.get('action')} for {result.get('document_id')}"
    )
    return jsonify(result), 200


@main_bp.route("/api/billing/community/<community_id>/period/<int:period_id>")
def api_billing_period(community_id, period_id):
    require_admin()
    try:
        period = db.get_billing_period(period_id, community_id)
    except db.BillingStoreError:
        abort(503)
    if not period:
        return jsonify({"error": _("Period not found")}), 404
    # Approver attribution stays in the LEG billing audit view and archive.
    return jsonify(
        {
            key: value
            for key, value in period.items()
            if key not in ("approved_by", "approved_at")
        }
    )


# --- Metrics ---
@main_bp.route("/metrics")
def metrics():
    stats = db.get_stats()
    communities = db.get_active_communities()
    return jsonify(
        {
            "active_communities": len(communities),
            "total_buildings": stats.get("total_buildings", 0),
            "registrations_today": stats.get("registrations_today", 0),
        }
    )


def create_app(config=None, *, load_environment=True, check_database=True):
    """Create one configured OpenLEG Flask application."""
    if load_environment:
        load_dotenv()
    read_only = release_mode.read_only_enabled()
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
        handlers=[logging.StreamHandler()],
    )
    application = private_http.PrivateURLFlask(__name__)
    application.config.from_mapping(app_config.build_config(os.environ, config))
    if check_database:
        with application.app_context():
            if not db.is_db_available():
                raise RuntimeError("PostgreSQL required. Set DATABASE_URL.")
    # Topology precondition: ProxyFix may only rewrite REMOTE_ADDR from
    # X-Forwarded-For when exactly one trusted reverse proxy sits in front of
    # the WSGI server. Without that topology the header is client-controlled,
    # so forwarded-header trust stays off unless explicitly enabled.
    if application.config["TRUSTED_PROXY_HOPS"] == 1:
        application.wsgi_app = ProxyFix(
            application.wsgi_app,
            x_for=1,
            x_proto=0,
            x_host=0,
            x_port=0,
            x_prefix=0,
        )
    release_mode.install_http_guard(application, read_only=read_only)
    i18n.init_app(application)
    init_oauth(application)
    application.context_processor(private_http.template_context)
    application.context_processor(site_release.template_context)
    application.context_processor(release_identity.template_context)
    verein_commands.init_app(application)

    public_site_base = app_config.validated_public_site_url(
        application.config["PUBLIC_SITE_URL"]
    )
    matomo_site_id = app_config.validated_matomo_site_id(
        application.config["MATOMO_SITE_ID"]
    )

    def public_site_url(path):
        if path.startswith("//"):
            raise ValueError("public site link must be a relative path")
        relative_path = path.lstrip("/")
        parsed_path = urlparse(relative_path)
        if parsed_path.scheme or parsed_path.netloc:
            raise ValueError("public site link must be a relative path")
        return i18n.localized_url(urljoin(f"{public_site_base}/", relative_path))

    application.jinja_env.globals["public_site_url"] = public_site_url
    application.jinja_env.globals["matomo_site_id"] = matomo_site_id
    application.jinja_env.globals["sandbox_url"] = app_config.validated_sandbox_url(
        application.config.get("SANDBOX_URL", "")
    )

    for blueprint in (
        main_bp,
        municipality_bp,
        pilot_bp,
        registry_api_bp,
        public_api_bp,
        health_bp,
        utility_bp,
        rangliste_bp,
        self_host_bp,
        admin_bp,
        cron_bp,
        operator_api_bp,
        telemetry_bp,
        equipment_bp,
        advisory_bp,
        site_release.site_bp,
        site_search_bp,
        verein_bp,
        events_bp,
        finance_bp,
        payments_bp,
    ):
        application.register_blueprint(blueprint)
    tenant_module.init_tenant_middleware(application, db=db)

    limiter.init_app(application)
    Talisman(
        application,
        frame_options="DENY",
        force_https=application.config["APP_BASE_URL"].startswith("https://"),
        session_cookie_secure=application.config["SESSION_COOKIE_SECURE"],
        content_security_policy={
            "default-src": "'self'",
            "script-src": [
                "'self'",
                "https://www.googletagmanager.com",
                "https://stats.openleg.ch",
            ],
            "style-src": ["'self'"],
            "img-src": [
                "'self'",
                "data:",
                "https://tile.openstreetmap.org",
                "https://www.googletagmanager.com",
                "https://www.google-analytics.com",
                "https://region1.google-analytics.com",
                "https://stats.openleg.ch",
            ],
            "font-src": ["'self'", "data:"],
            "connect-src": [
                "'self'",
                "https://www.google-analytics.com",
                "https://region1.google-analytics.com",
                "https://www.googletagmanager.com",
                "https://stats.openleg.ch",
            ],
            "object-src": "'none'",
            "base-uri": "'self'",
            "form-action": "'self'",
            "frame-ancestors": "'none'",
        },
        content_security_policy_nonce_in=["script-src"],
    )
    logger.info("Security features enabled")

    return application


def _dev_port(app_base_url, default=5003):
    return urlparse(app_base_url).port or default


if __name__ == "__main__":
    application = create_app()
    private_http.protect_request_logs("werkzeug")
    application.run(
        port=_dev_port(application.config["APP_BASE_URL"]), host="127.0.0.1"
    )
