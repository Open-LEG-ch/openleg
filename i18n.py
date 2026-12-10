# SPDX-License-Identifier: AGPL-3.0-or-later
"""Request-local presentation languages; domain values remain language-neutral."""

import re
from datetime import UTC, date, datetime
from functools import wraps
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from zoneinfo import ZoneInfo

from babel.dates import format_date, format_time
from babel.numbers import format_decimal
from flask import (
    current_app,
    g,
    has_app_context,
    has_request_context,
    render_template,
    request,
    session,
)
from flask_babel import Babel, get_locale
from flask_babel import gettext as babel_gettext
from flask_babel import ngettext as babel_ngettext
from flask_babel import pgettext as babel_pgettext
from jinja2 import pass_context
from werkzeug.exceptions import HTTPException

from locale_policy import extended_locales_enabled, normalize_locale, resolve_locale
from translation_markers import gettext_noop

SUPPORTED_LOCALES = {"de_CH": "Deutsch", "fr_CH": "Français"}
RELEASE_LOCALES = {
    "de_CH": "Deutsch",
    "fr_CH": "Français",
    "en": "English",
    "it_CH": "Italiano",
}


def supported_locales():
    return RELEASE_LOCALES if extended_locales_enabled() else SUPPORTED_LOCALES


LOCALIZED_ASSETS = frozenset(
    {
        "/static/images/og-image.png",
        "/static/images/og-image.svg",
        "/static/images/release/og-image.png",
        "/static/images/product/resident-dashboard.gif",
        "/static/images/product/resident-dashboard-static.webp",
        "/static/images/product/municipality-dashboard.gif",
        "/static/images/product/municipality-dashboard-static.webp",
        "/static/images/product/leg-formation.gif",
        "/static/images/product/leg-formation-static.webp",
        "/static/images/screenshots/dashboard-gemeinde.webp",
        "/static/images/brand/flow-how-it-works.svg",
        "/static/images/brand/flow-gemeinden.svg",
        "/static/images/brand/flow-open-source.svg",
    }
)


def localized_asset(path):
    """Choose a shipped media variant; photos, brands and other URLs stay neutral."""
    if path not in LOCALIZED_ASSETS:
        return path
    selected = (
        str(get_locale())
        if has_app_context() and "babel" in current_app.extensions
        else "de_CH"
    )
    if selected == "de_CH":
        return path
    directory, filename = path.rsplit("/", 1)
    candidate = directory + "/" + selected.replace("_", "-") + "/" + filename
    if (Path(__file__).resolve().parent / candidate.lstrip("/")).is_file():
        return candidate
    if has_request_context():
        g.untranslated_media = True
    return path


HTTP_ERROR_TITLES = {
    400: gettext_noop("Ungültige Anfrage"),
    401: gettext_noop("Anmeldung erforderlich"),
    403: gettext_noop("Zugriff verweigert"),
    404: gettext_noop("Seite nicht gefunden"),
    405: gettext_noop("Methode nicht erlaubt"),
    406: gettext_noop("Format nicht verfügbar"),
    408: gettext_noop("Zeitüberschreitung der Anfrage"),
    409: gettext_noop("Aktion derzeit nicht möglich"),
    410: gettext_noop("Inhalt nicht mehr verfügbar"),
    413: gettext_noop("Anfrage zu gross"),
    415: gettext_noop("Dateiformat nicht unterstützt"),
    422: gettext_noop("Angaben können nicht verarbeitet werden"),
    500: gettext_noop("Interner Fehler"),
    501: gettext_noop("Funktion nicht verfügbar"),
    502: gettext_noop("Fehler beim vorgelagerten Dienst"),
    503: gettext_noop("Dienst vorübergehend nicht verfügbar"),
    504: gettext_noop("Zeitüberschreitung beim vorgelagerten Dienst"),
}


def format_period_label(value):
    """Localize display month names without changing frozen invoice values."""
    months = (
        "Januar",
        "Februar",
        "März",
        "April",
        "Mai",
        "Juni",
        "Juli",
        "August",
        "September",
        "Oktober",
        "November",
        "Dezember",
    )
    match = re.fullmatch(r"([A-Za-zä]+) ([0-9]{4})", str(value))
    if not match or match[1] not in months:
        return value
    locale = (
        str(get_locale())
        if has_app_context() and "babel" in current_app.extensions
        else "de_CH"
    )
    # Preserve existing German casing and formatting byte for byte.
    if locale == "de_CH":
        return value
    return format_date(
        date(int(match[2]), months.index(match[1]) + 1, 1),
        format="MMMM yyyy",
        locale=locale,
    )


def format_rate_label(value):
    """Translate only a canonical display unit; never parse or round money."""
    suffix = " Rp./kWh"
    if isinstance(value, str) and value.endswith(suffix):
        return value[: -len(suffix)] + " " + gettext("Rp./kWh")
    return gettext(value) if isinstance(value, str) else value


def format_number_label(value, places=None):
    """Format display-only counts without rounding or altering stored values."""
    locale = (
        str(get_locale())
        if has_app_context() and "babel" in current_app.extensions
        else "de_CH"
    )
    pattern = "#,##0." + "0" * places if places is not None else None
    return format_decimal(
        value, format=pattern, locale=locale, decimal_quantization=places is not None
    )


def format_date_label(value, *, pattern="long"):
    if value is None:
        return ""
    if isinstance(value, datetime):
        if value.utcoffset() is not None:
            value = value.astimezone(ZoneInfo("Europe/Zurich"))
        value = value.date()
    locale = (
        str(get_locale())
        if has_app_context() and "babel" in current_app.extensions
        else "de_CH"
    )
    return format_date(value, format=pattern, locale=locale)


def format_timestamp_label(value):
    """Show an audit timestamp in Swiss local time, including legacy UTC dates."""
    if value.utcoffset() is None:
        value = value.replace(tzinfo=UTC)
    local = value.astimezone(ZoneInfo("Europe/Zurich"))
    return f"{format_date_label(local)}, {format_time(local, format='short', locale=str(get_locale() or 'de_CH'))}"


def gettext(message, **variables):
    """Keep domain helpers usable without a configured Flask application."""
    if not has_app_context() or "babel" not in current_app.extensions:
        return message % variables if variables else message
    return babel_gettext(message, **variables)


def pgettext(context, message, **variables):
    """Translate a source text whose wording depends on where it appears."""
    if not has_app_context() or "babel" not in current_app.extensions:
        return message % variables if variables else message
    return babel_pgettext(context, message, **variables)


def ngettext(singular, plural, number, **variables):
    """Use the catalog's plural rules when available, German otherwise."""
    if not has_app_context() or "babel" not in current_app.extensions:
        message = singular if number == 1 else plural
        return message % {"num": number, **variables}
    return babel_ngettext(singular, plural, number, **variables)


def select_locale():
    """Resolve explicit choice, signed session, tenant, then installation default.

    Keep German as the existing default instead of silently switching existing
    installations based on a browser's Accept-Language header.
    """
    default = (
        normalize_locale(current_app.config.get("BABEL_DEFAULT_LOCALE")) or "de_CH"
    )
    if not has_request_context():
        return default
    return resolve_locale(
        request.args.get("lang"),
        session.get("locale"),
        getattr(g, "tenant", {}).get("locale"),
        default,
    )


def language_switch_url(locale):
    """Retain page/filter context without accepting a redirect destination."""
    selected = normalize_locale(locale)
    if selected is None:
        raise ValueError("Unsupported display language")
    if not has_request_context():
        return "/?" + urlencode({"lang": selected.replace("_", "-")})
    arguments = [
        (key, value) for key, value in request.args.items(multi=True) if key != "lang"
    ]
    arguments.append(("lang", selected.replace("_", "-")))
    # Confirmation has consumed the credential by the time its page renders.
    # Language selection must lead to a stable access request, not replay it.
    path = (
        "/verein/mitglied/zugang"
        if request.path.startswith("/verein/bestaetigen/")
        else request.path
    )
    return "/" + path.lstrip("/") + "?" + urlencode(arguments)


def localized_url(url, locale=None):
    """Carry a display choice into links, including durable recipient links.

    An explicit recipient locale always travels with the URL. Keep historical
    German URLs only for implicit choices on German-default installations.
    """
    selected = normalize_locale(locale, extended=True)
    if selected is None:
        selected = (
            str(get_locale())
            if has_app_context() and "babel" in current_app.extensions
            else select_locale()
            if has_app_context()
            else "de_CH"
        )
    parts = urlsplit(url)
    default = (
        normalize_locale(current_app.config.get("BABEL_DEFAULT_LOCALE"))
        if has_app_context()
        else "de_CH"
    )
    arguments = parse_qsl(parts.query, keep_blank_values=True)
    if (
        selected == "de_CH"
        and default == "de_CH"
        and locale is None
        and all(
            normalize_locale(value) == selected
            for key, value in arguments
            if key == "lang"
        )
    ):
        return url
    arguments = [(key, value) for key, value in arguments if key != "lang"]
    arguments.append(("lang", selected.replace("_", "-")))
    return urlunsplit(
        (parts.scheme, parts.netloc, parts.path, urlencode(arguments), parts.fragment)
    )


def public_language_url(path, locale):
    """Stable query equivalents; never move private or machine routes."""
    selected = normalize_locale(locale)
    if selected is None:
        raise ValueError("Unsupported display language")
    parts = urlsplit(path)
    arguments = [
        (key, value)
        for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if key != "lang"
    ]
    default = (
        normalize_locale(current_app.config.get("BABEL_DEFAULT_LOCALE")) or "de_CH"
    )
    if selected != "de_CH" or default != "de_CH":
        arguments.append(("lang", selected.replace("_", "-")))
    return urlunsplit(
        (parts.scheme, parts.netloc, parts.path, urlencode(arguments), "")
    )


def public_canonical_path(path):
    return (
        public_language_url(path, str(get_locale()))
        if extended_locales_enabled()
        else path
    )


def _request_local_filter(formatter):
    @pass_context
    @wraps(formatter)
    def render(_context, *args, **kwargs):
        return formatter(*args, **kwargs)

    return render


def init_app(app):
    """Install gettext in Python/Jinja and publish presentation-only metadata."""
    app.config.setdefault("BABEL_DEFAULT_LOCALE", "de_CH")
    app.config.setdefault("BABEL_DEFAULT_TIMEZONE", "Europe/Zurich")
    default = normalize_locale(
        app.config["BABEL_DEFAULT_LOCALE"],
        extended=app.config.get("SITE_RELEASE_ENABLED") is True,
    )
    if not default:
        raise ValueError(
            "BABEL_DEFAULT_LOCALE must be a supported active presentation locale"
        )
    app.config["BABEL_DEFAULT_LOCALE"] = default
    Babel(app, configure_jinja=False, locale_selector=select_locale)
    app.jinja_env.add_extension("jinja2.ext.i18n")
    # Old-style Jinja preserves literal '%' in German source text. Flask-Babel's
    # gettext still supports named interpolation when kwargs are supplied.
    app.jinja_env.install_gettext_callables(
        gettext, ngettext, newstyle=False, pgettext=pgettext
    )
    app.jinja_env.globals.update(
        public_language_url=public_language_url,
        public_canonical_path=public_canonical_path,
    )
    # Locale-sensitive filters must execute per render, even for literals.
    # Without pass_context Jinja folds them into the compiled template cache.
    for name, formatter in {
        "periodlabel": format_period_label,
        "ratelabel": format_rate_label,
        "numberlabel": format_number_label,
        "datelabel": format_date_label,
        "timestamplabel": format_timestamp_label,
        "localized_url": localized_url,
        "localized_asset": localized_asset,
    }.items():
        app.jinja_env.filters[name] = _request_local_filter(formatter)

    @app.errorhandler(HTTPException)
    def localized_http_error(error):
        # Preserve status and protocol headers (Allow, Retry-After, etc.).
        # Never expose exception descriptions, which can contain private data.
        import api_errors

        if api_errors.is_versioned_api(request.path):
            return api_errors.http_error_response(error)
        response = error.get_response()
        if response.mimetype == "text/html":
            title = HTTP_ERROR_TITLES.get(
                error.code, gettext_noop("Anfrage nicht möglich")
            )
            response.set_data(
                render_template(
                    "http_error.html", status=error.code, title=gettext(title)
                )
            )
        return response

    @app.before_request
    def remember_language():
        selected = normalize_locale(request.args.get("lang"))
        view = app.view_functions.get(request.endpoint)
        if getattr(view, "keeps_session_language", False):
            return  # The response still follows `lang`; the session does not.
        if request.method == "GET" and selected and request.endpoint != "static":
            session["locale"] = selected

    @app.context_processor
    def language_context():
        return {
            "current_locale": str(get_locale()).replace("_", "-"),
            "supported_locales": supported_locales(),
            "language_switch_url": language_switch_url,
        }

    @app.after_request
    def language_headers(response):
        if response.mimetype in {"text/html", "image/svg+xml"}:
            language = str(get_locale()).replace("_", "-")
            if request.endpoint == "static":
                language = next(
                    (
                        locale.replace("_", "-")
                        for locale in supported_locales()
                        if "/" + locale.replace("_", "-") + "/" in request.path
                    ),
                    "de-CH",
                )
            response.headers["Content-Language"] = language
            response.vary.add("Cookie")
        return response
