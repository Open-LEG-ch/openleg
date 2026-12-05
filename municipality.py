# SPDX-License-Identifier: AGPL-3.0-or-later
"""
Municipality onboarding for OpenLEG platform.
Handles Gemeinde signup, admin dashboard, LEG formation KPIs.
"""

import hmac
import logging
import secrets

import psycopg2
from email_validator import validate_email
from flask import (
    Blueprint,
    abort,
    current_app,
    jsonify,
    redirect,
    render_template,
    request,
    session,
)

import access_token
import database as db
import email_utils
import municipality_profile
import public_mail
import pv_data
import security_utils
from cantons import SWISS_CANTONS
from email_localization import gettext, recipient_locale
from i18n import gettext as _
from i18n import localized_url, ngettext, normalize_locale, select_locale
from ranking import Ranking
from security_extensions import rate_limit
from translation_markers import gettext_noop

logger = logging.getLogger(__name__)

municipality_bp = Blueprint("municipality", __name__, url_prefix="/gemeinde")
pilot_bp = Blueprint("pilot", __name__, url_prefix="/pilotgemeinde")

PILOT_MUNICIPALITIES = municipality_profile.PILOT_MUNICIPALITIES


@municipality_bp.route("/onboarding")
def onboarding():
    return render_template(
        "gemeinde/onboarding.html",
        site_url=request.url_root.rstrip("/"),
        canonical_path="/gemeinde/onboarding",
    )


@municipality_bp.route("/register", methods=["POST"])
def register():
    data = request.json or {}
    bfs = data.get("bfs_number")
    admin_email = data.get("admin_email", "").strip()

    if not bfs or not admin_email:
        return jsonify({"error": _("BFS-Nummer und E-Mail erforderlich.")}), 400

    is_valid, normalized, error = security_utils.validate_email_address(admin_email)
    if not is_valid:
        return jsonify({"error": _(error)}), 400

    profile = db.get_municipality_profile(int(bfs))
    if not profile:
        return jsonify({"error": _("Unbekannte BFS-Nummer.")}), 400

    name = (profile.get("name") or "").strip()
    kanton = (profile.get("kanton") or "").strip().upper()[:2]
    population = profile.get("population")
    subdomain = (
        name.lower()
        .replace(" ", "-")
        .replace("ü", "ue")
        .replace("ä", "ae")
        .replace("ö", "oe")
    )

    try:
        claim_id = db.submit_municipality_claim(
            int(bfs),
            name,
            normalized,
            kanton=kanton or "ZH",
            population=population,
            subdomain=subdomain,
        )
    except psycopg2.Error:
        logger.exception("Failed to submit municipality claim for BFS %s", bfs)
        return jsonify({"error": _("Registrierung fehlgeschlagen.")}), 503
    if claim_id:
        db.track_event("municipality_registered", data={"bfs": bfs, "name": name})
    return jsonify(
        {
            "success": True,
            "message": _(
                "Falls wir Ihre Anfrage freigeben, senden wir Ihnen einen Zugangslink per E-Mail."
            ),
        }
    )


ONBOARDING_STATUS_LABELS = {
    "pending": gettext_noop("In Prüfung"),
    "registered": gettext_noop("Registriert"),
    "active": gettext_noop("Aktiv"),
    "verified": gettext_noop("Verifiziert"),
}


def _dashboard_context(muni):
    """Read dashboard metrics and select the municipality invitation URL."""
    subdomain = (muni.get("subdomain") or "").strip()
    stats = db.get_stats(city_id=subdomain or None) or {}
    profile = None
    if muni.get("bfs_number"):
        try:
            profile = db.get_municipality_profile(int(muni["bfs_number"]))
        except Exception:
            logger.warning(
                "municipality profile load failed for bfs=%s",
                muni.get("bfs_number"),
                exc_info=True,
            )
            profile = None
    profile = profile or {}
    try:
        interest_summary = (
            db.get_municipality_interest_summary(int(muni["bfs_number"]), strict=True)
            if muni.get("bfs_number")
            else {}
        )
    except db.InterestReadUnavailable:
        interest_summary = None
    role_labels = {
        "owner": gettext_noop("Eigentümer/in"),
        "tenant": gettext_noop("Mieter/in"),
        "solar_producer": gettext_noop("Solarstromproduzent/in"),
        "local_business": gettext_noop("Lokales Unternehmen"),
        "municipality_organisation": gettext_noop("Gemeinde/Organisation"),
    }
    if current_app.config.get("SANDBOX_SIMULATION"):
        invite_url = (
            current_app.config["APP_BASE_URL"].rstrip("/") + "/sandbox/onboarding"
        )
    elif subdomain:
        invite_url = f"https://{subdomain}.openleg.ch"
    else:
        invite_url = current_app.config["APP_BASE_URL"].rstrip("/")
    return {
        "municipality": muni,
        "status_label": ONBOARDING_STATUS_LABELS.get(
            muni.get("onboarding_status"), gettext_noop("In Prüfung")
        ),
        "stats": stats,
        "solar_score": profile.get("pv_score_pct"),
        "energy_score": profile.get("energy_transition_score"),
        "invite_url": localized_url(invite_url, locale=select_locale()),
        "interest_summary": interest_summary,
        "interest_roles": [
            {"label": role_labels.get(role, role), "count": count}
            for role, count in ((interest_summary or {}).get("roles") or {}).items()
        ],
        "error": None,
    }


def _session_municipality():
    municipality_id = session.get("municipality_id")
    claim_id = session.get("municipality_claim_id")
    if municipality_id and claim_id:
        try:
            muni = db.get_municipality(municipality_id=municipality_id, strict=True)
        except psycopg2.Error:
            logger.exception("Failed to look up municipality dashboard session")
            abort(503)
        if muni and muni.get("approved_claim_id") == claim_id:
            return muni
    return None


@municipality_bp.route("/dashboard")
def dashboard():
    muni = _session_municipality()
    if not muni:
        session.pop("municipality_id", None)
        session.pop("municipality_claim_id", None)
        session.pop("municipality_csrf_token", None)
        return render_template(
            "gemeinde/dashboard.html",
            municipality=None,
            error=(
                _("Der Zugangslink ist ungültig oder bereits verwendet.")
                if request.args.get("access") == "invalid"
                else None
            ),
            access_required=True,
        )

    return render_template("gemeinde/dashboard.html", **_dashboard_context(muni))


@municipality_bp.route("/access/request", methods=["POST"])
@rate_limit("5 per minute")
def access_request():
    email = request.form.get("email", "").strip()
    generic_message = _(
        "Falls die Adresse berechtigt ist und wir eine E-Mail senden können, "
        "erhalten Sie einen Link. Falls keine E-Mail ankommt, versuchen Sie es "
        "in einer Stunde erneut."
    )
    is_valid, normalized_email, _error = security_utils.validate_email_address(email)
    if is_valid and normalized_email:
        public_mail.enqueue("municipality_access", normalized_email)
    return render_template(
        "gemeinde/dashboard.html",
        municipality=None,
        error=None,
        access_required=True,
        access_request_message=generic_message,
    )


def send_municipality_access_email(municipality, email) -> bool:
    token = access_token.issue(
        access_token.MUNICIPALITY, db, municipality["id"], ttl_seconds=900
    )
    if not token:
        return False
    admin_id = municipality.get("admin_building_id")
    profile = db.get_building(admin_id) if admin_id else None
    locale = recipient_locale(profile, email)
    url = access_token.access_url(
        access_token.MUNICIPALITY, current_app.config["APP_BASE_URL"], token
    )
    url = localized_url(url, locale=locale)
    try:
        local, separator, domain = email.rpartition("@")
        if not domain.isascii():
            ascii_domain = validate_email(
                email, check_deliverability=False
            ).ascii_domain
            email = f"{local}{separator}{ascii_domain}"
        return email_utils.send_email(
            email,
            gettext("Ihr Gemeinde-Dashboard-Zugangslink", locale=locale),
            gettext(
                "Öffnen Sie Ihr Gemeinde-Dashboard über diesen Link:\n\n"
                "%(url)s\n\nFalls Sie diesen Link nicht angefordert haben, "
                "können Sie diese E-Mail ignorieren.",
                locale=locale,
                url=url,
            ),
            private=True,
        )
    except Exception:
        current_app.logger.exception(
            "Failed to send municipality dashboard access email"
        )
        return False


@municipality_bp.route("/access/<token>")
def access_exchange(token):
    try:
        claim = access_token.consume_record(access_token.MUNICIPALITY, db, token)
    except psycopg2.Error:
        logger.exception("Failed to exchange municipality dashboard access token")
        abort(503)
    if not claim:
        response = redirect("/gemeinde/dashboard?access=invalid")
    else:
        locale = normalize_locale(session.get("locale"))
        session.clear()
        if locale:
            session["locale"] = locale
        session.permanent = True
        session["municipality_id"] = claim["municipality_id"]
        session["municipality_claim_id"] = claim["approved_claim_id"]
        session["municipality_csrf_token"] = secrets.token_urlsafe(32)
        response = redirect("/gemeinde/dashboard")
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


@municipality_bp.route("/logout", methods=["POST"])
def logout():
    muni = _session_municipality()
    submitted = request.form.get("csrf_token", "")
    expected = session.get("municipality_csrf_token", "")
    if not muni:
        abort(401)
    if (
        not isinstance(submitted, str)
        or not submitted.isascii()
        or not expected
        or not hmac.compare_digest(submitted, expected)
    ):
        abort(400)
    db.revoke_municipality_access_tokens(muni["id"])
    locale = normalize_locale(session.get("locale"))
    session.clear()
    if locale:
        session["locale"] = locale
    return redirect("/")


@municipality_bp.route("/dashboard/demo")
def dashboard_demo():
    """Fake, click-through municipality dashboard for demos and screenshots."""
    return render_template(
        "gemeinde/dashboard.html",
        municipality={
            "name": "Baden",
            "bfs_number": 4021,
            "subdomain": "baden",
            "dso_name": "Regionalwerke AG Baden",
            "onboarding_status": "active",
        },
        status_label=gettext_noop("Aktiv"),
        stats={"total_buildings": 42, "registrations_today": 3},
        solar_score=34,
        energy_score=61,
        invite_url=localized_url("https://baden.openleg.ch", locale=select_locale()),
        interest_summary={
            "verified_total": 42,
            "last_30_days": 3,
            "has_solar": 11,
            "address_problems": 2,
        },
        interest_roles=[
            {"label": gettext_noop("Eigentümer/in"), "count": 27},
            {"label": gettext_noop("Mieter/in"), "count": 15},
        ],
        error=None,
    )


@municipality_bp.route("/api/municipalities")
def api_municipalities():
    profiles = db.get_all_municipality_profiles()
    return jsonify(
        {
            "municipalities": [
                {
                    "bfs": p.get("bfs_number"),
                    "name": p.get("name", ""),
                    "population": p.get("population"),
                    "score": float(p.get("energy_transition_score", 0) or 0),
                    "kanton": p.get("kanton", ""),
                }
                for p in profiles
            ]
        }
    )


@municipality_bp.route("/profil/<int:bfs>")
def profil(bfs):
    try:
        ctx = municipality_profile.profile_context(
            bfs, site_url=request.url_root.rstrip("/")
        )
    except db.MunicipalityProfileUnavailable:
        abort(503)
    if ctx is None:
        abort(404)
    try:
        interest_count = db.get_interest_count(bfs, strict=True) or 0
    except db.InterestReadUnavailable:
        interest_count = None
    ctx["interest_count"] = interest_count
    ctx["interest_label"] = _public_interest_label(interest_count, confirmed=True)
    return render_template("gemeinde/profil.html", **ctx)


@pilot_bp.route("/<slug>")
def pilot_case_study(slug):
    ctx = municipality_profile.pilot_context(
        slug, site_url=request.url_root.rstrip("/")
    )
    if ctx is None:
        abort(404)
    return render_template("gemeinde/pilotgemeinde.html", **ctx)


def _normalize_kanton_param(raw_value):
    raw = (raw_value or "all").strip().upper()
    if raw in ("", "ALL"):
        return None, "all"
    if raw in SWISS_CANTONS:
        return raw, raw
    return None, "all"


def _public_interest_label(count, *, confirmed=False):
    if count is None:
        return _("Nicht verfügbar")
    count = max(0, int(count or 0))
    if 0 < count < 3:
        # Preserve the existing privacy threshold; never expose an exact count.
        return (
            _("< 3 bestätigte Interessierte") if confirmed else _("< 3 Interessierte")
        )
    if confirmed:
        return ngettext(
            "%(num)s bestätigte Interessierte",
            "%(num)s bestätigte Interessierte",
            count,
        )
    return ngettext("%(num)s Interessierte", "%(num)s Interessierte", count)


@municipality_bp.route("/verzeichnis")
def verzeichnis():
    kanton_filter, kanton = _normalize_kanton_param(request.args.get("kanton"))
    order_by = request.args.get("sort", "energy_transition_score")
    query = request.args.get("q", "").strip()
    profile_order = "name" if order_by == "interest" else order_by
    profiles = db.get_all_municipality_profiles(
        kanton=kanton_filter,
        order_by=profile_order,
        descending=profile_order == "leg_value_gap_chf",
    )
    if order_by in {
        "energy_transition_score",
        "population",
        "pv_score_pct",
    }:
        profiles = list(reversed(profiles))
    if query:
        profiles = [
            profile
            for profile in profiles
            if query.lower() in (profile.get("name", "") or "").lower()
        ]
    ranking_rows = {row["bfs_number"]: row for row in Ranking.load().national()}
    try:
        interest_counts = db.get_interest_counts_by_bfs(strict=True)
    except db.InterestReadUnavailable:
        interest_counts = None
    for profile in profiles:
        row = ranking_rows.get(profile.get("bfs_number"), {})
        profile["pv_rank"] = row.get("rank")
        profile["display_score"] = row.get("display_score")
        profile["score_over_100"] = row.get("score_over_100")
        interest_count = (
            interest_counts.get(profile.get("bfs_number"), 0)
            if interest_counts is not None
            else None
        )
        profile["interest_count"] = interest_count
        profile["interest_label"] = _public_interest_label(interest_count)
    if order_by == "interest" and interest_counts is not None:
        profiles.sort(
            key=lambda profile: (
                -(
                    1
                    if 0 < profile["interest_count"] < 3
                    else profile["interest_count"]
                ),
                (profile.get("name") or "").casefold(),
            )
        )
    limit = request.args.get("limit", type=int)
    if limit is not None:
        profiles = profiles[: max(0, limit)]
    return render_template(
        "gemeinde/verzeichnis.html",
        profiles=profiles,
        kanton=kanton,
        query=query,
        sort="name" if order_by == "interest" and interest_counts is None else order_by,
        interest_available=interest_counts is not None,
        site_url=request.url_root.rstrip("/"),
        canton_options=[
            ("all", gettext_noop("Alle Kantone")),
            *((code, code) for code in sorted(SWISS_CANTONS)),
        ],
        canonical_path="/gemeinde/verzeichnis",
        data_vintage=pv_data.SNAPSHOT_YEAR,
        plant_match_rate=pv_data.PLANT_MATCH_RATE_PCT,
    )
