# SPDX-License-Identifier: AGPL-3.0-or-later
"""Pre-registered public OAuth clients, authorization code and S256 PKCE."""

import base64
import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import uuid
from urllib.parse import parse_qsl, urlencode, urlsplit

from flask import (
    Blueprint,
    current_app,
    jsonify,
    redirect,
    render_template,
    request,
    session,
)
from werkzeug.urls import iri_to_uri

import database as db
import formation_wizard
from app_config import validated_public_site_url
from i18n import gettext as _
from operator_api import CAPABILITIES, _admin_for, _require_csrf, _token_hash
from translation_markers import gettext_noop as _N

oauth_bp = Blueprint("oauth", __name__)

PROTOCOL_FIELDS = frozenset(
    {
        "response_type",
        "client_id",
        "redirect_uri",
        "scope",
        "state",
        "code_challenge",
        "code_challenge_method",
        "resource",
    }
)
RESPONSE_PARAMETERS = frozenset(
    {"code", "state", "error", "error_description", "error_uri", "iss"}
)
CONSENT_FIELDS = frozenset(
    {
        "capabilities",
        "community_id",
        "capabilities_present",
        "csrf_token",
        "decision",
    }
)


@oauth_bp.get("/.well-known/oauth-authorization-server")
def metadata():
    issuer = current_app.config["OAUTH_ISSUER"]
    return jsonify(
        issuer=issuer,
        authorization_endpoint=issuer + "/oauth/authorize",
        token_endpoint=issuer + "/oauth/token",
        response_types_supported=["code"],
        grant_types_supported=["authorization_code", "refresh_token"],
        code_challenge_methods_supported=["S256"],
        token_endpoint_auth_methods_supported=["none"],
        # RFC 9207: every redirect to the client names this issuer.
        authorization_response_iss_parameter_supported=True,
    )


@oauth_bp.after_request
def private_headers(response):
    response.headers.update(
        {
            "Cache-Control": "no-store",
            "Pragma": "no-cache",
            "Referrer-Policy": "no-referrer",
        }
    )
    return response


@oauth_bp.after_app_request
def allow_consent_callback(response):
    # Run after Talisman and the private-response policy have set the CSP.
    source = request.environ.get("openleg.oauth_consent_callback_source")
    if source and response.status_code == 200:
        policy = response.content_security_policy
        if policy.form_action == "'self'":
            policy.form_action = f"'self' {source}"
    return response


# Exact registered spellings whose port a local host may choose.
_LOOPBACK_NETLOCS = frozenset({"localhost", "127.0.0.1", "[::1]"})


def registered_redirect(client, requested):
    """Return the client's redirect URI that the request names, or None.

    A registered URI matches itself exactly. An http loopback URI registered
    without a port also matches the same URI with any port from 1 to 65535
    (RFC 8252 section 7.3), so a local host can listen on a free port. The
    port must be plain digits without a leading zero, so the result is the
    registered text with only that port added.
    """
    if not isinstance(requested, str):
        return None
    for uri in client["redirect_uris"]:
        if requested == uri:
            return uri
        netloc = urlsplit(uri).netloc
        origin = "http://" + netloc
        if netloc not in _LOOPBACK_NETLOCS or not uri.startswith(origin):
            continue
        match = re.fullmatch(
            re.escape(origin + ":")
            + "([1-9][0-9]{0,4})"
            + re.escape(uri[len(origin) :]),
            requested,
        )
        if match and int(match[1]) <= 65535:
            return requested
    return None


def _callback_origin(parsed):
    return iri_to_uri(validated_public_site_url(f"{parsed.scheme}://{parsed.netloc}"))


_PLAIN_HOST = re.compile(
    r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)*"
)


def _ends_in_number(host):
    # WHATWG URL parsing treats such a host as IPv4 (for example 127.1 or
    # 0x7f.0.0.1) and navigates to the normalized address, which a CSP host
    # source written in the registered form never matches.
    labels = host.split(".")
    if len(labels) > 1 and not labels[-1]:
        labels.pop()
    return re.fullmatch(r"[0-9]+|0[xX][0-9a-fA-F]*", labels[-1]) is not None


def _callback_csp_source(uri):
    """Return the callback origin as a form-action source, or None.

    None selects the Refresh fallback. Only plain ASCII host names and
    127.0.0.1 are emitted, because a browser normalizes any other host form
    (percent-encoding, IPv4 aliases, other IP literals) before it compares
    the navigation with the policy.
    """
    try:
        origin = _callback_origin(urlsplit(uri))
    except ValueError:
        return None
    host = urlsplit(origin).hostname
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        if _ends_in_number(host) or not _PLAIN_HOST.fullmatch(host):
            return None
        return origin
    # CSP host sources only portably support 127.0.0.1 among IP literals.
    return origin if str(address) == "127.0.0.1" else None


def downstream_token(access_token):
    # Only the authorization server holds the key for the operator audience.
    return (
        "olk_"
        + hmac.new(
            bytes.fromhex(current_app.config["OAUTH_DOWNSTREAM_KEY"]),
            ("oauth-downstream:" + access_token).encode(),
            hashlib.sha256,
        ).hexdigest()
    )


def invalid(error="invalid_request", status=400):
    return jsonify(error=error), status


def scopes(value):
    words = value.split()
    communities = [s[10:] for s in words if s.startswith("community:")]
    caps = [s for s in words if not s.startswith("community:")]
    if (
        len(communities) > 1
        or (communities and not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", communities[0]))
        or not caps
        or len(words) != len(set(words))
        or not set(caps) <= CAPABILITIES
    ):
        raise ValueError
    return communities[0] if communities else None, caps


@oauth_bp.route("/oauth/authorize", methods=["GET", "POST"])
def authorize():
    p = request.args if request.method == "GET" else request.form
    if any(len(p.getlist(k)) != 1 for k in p if k != "capabilities"):
        return invalid()
    client = current_app.config.get("OAUTH_CLIENTS", {}).get(p.get("client_id"))
    # Redirect only to a registered URI, with at most a loopback port added.
    uri = registered_redirect(client, p.get("redirect_uri")) if client else None
    if uri is None:
        return invalid()
    callback_source = _callback_csp_source(uri)

    def callback(**query):
        if "state" in p:
            query["state"] = p["state"]
        # RFC 9207 lets the client reject a response from a mixed-up issuer.
        query["iss"] = current_app.config["OAUTH_ISSUER"]
        response = redirect(uri + ("&" if "?" in uri else "?") + urlencode(query))
        if request.method == "POST" and callback_source is None:
            # Refresh starts a separate navigation for an IP literal that
            # cannot be listed in form-action. The redirect body offers a link.
            response.status_code = 200
            location = iri_to_uri(response.headers.pop("Location"))
            response.headers["Refresh"] = f"0; url={location}"
        return response

    if request.method == "POST" and set(p) - PROTOCOL_FIELDS - CONSENT_FIELDS:
        return callback(error="invalid_request")
    if p.get("resource") != current_app.config["OAUTH_RESOURCE"]:
        return callback(error="invalid_target")
    if p.get("response_type") != "code":
        return callback(error="unsupported_response_type")
    if p.get("code_challenge_method") != "S256" or not re.fullmatch(
        r"[A-Za-z0-9_-]{43}", p.get("code_challenge", "")
    ):
        return callback(error="invalid_request")
    try:
        community, caps = scopes(p.get("scope", ""))
    except ValueError:
        return callback(error="invalid_scope")
    building = session.get("dashboard_building_id")
    if not building:
        return callback(error="access_denied")
    communities = [
        row
        for row in formation_wizard.get_user_communities(building)
        if _admin_for(row["community_id"], building)
    ]
    chosen = p.get("community_id", community) if request.method == "POST" else community
    if not communities or (
        chosen and chosen not in {r["community_id"] for r in communities}
    ):
        return callback(error="access_denied")
    if request.method == "POST":
        if not _require_csrf():
            return callback(error="access_denied")
        if p.get("decision") != "approve":
            return callback(error="access_denied")
        community = chosen
        if not community:
            return callback(error="invalid_scope")
        selected = p.getlist("capabilities")
        if not selected or not set(selected) <= set(caps):
            return callback(error="invalid_scope")
        caps = list(dict.fromkeys(selected))
    if request.method == "GET":
        session.setdefault("dashboard_csrf_token", secrets.token_urlsafe(32))
        request.environ["openleg.oauth_consent_callback_source"] = callback_source
        return render_template(
            "oauth_consent.html",
            client=client["name"],
            community=chosen,
            communities=communities,
            # Writes start unchecked: approving unchanged grants only reads.
            read_capabilities=[(c, _(LABELS[c])) for c in caps if c.endswith(".read")],
            write_capabilities=[
                (c, _(LABELS[c])) for c in caps if not c.endswith(".read")
            ],
            fields={k: p[k] for k in PROTOCOL_FIELDS if k in p},
            csrf=session["dashboard_csrf_token"],
            _=_,
            private_page=True,
        )
    code = "olc_" + secrets.token_urlsafe(32)
    payload = {
        k: p[k]
        for k in (
            "client_id",
            "redirect_uri",
            "code_challenge",
            "resource",
            "scope",
        )
    }
    payload["scope"] = " ".join(["community:" + community, *caps])
    payload.update(
        community_id=community,
        capabilities=caps,
        building_id=building,
        name=client["name"],
        issuer=current_app.config["OAUTH_ISSUER"],
    )
    db.save_oauth_code(_token_hash(code), payload)

    return callback(code=code)


@oauth_bp.post("/oauth/token")
def token():
    p = request.form
    if any(len(p.getlist(k)) != 1 for k in p):
        return invalid()
    if p.get("grant_type") == "refresh_token":
        if p.get("resource") != current_app.config["OAUTH_RESOURCE"]:
            return invalid("invalid_target")
        if p.get("client_id") not in current_app.config.get("OAUTH_CLIENTS", {}):
            return invalid("invalid_grant")
        access = "ola_" + secrets.token_urlsafe(32)
        refresh = "olr_" + secrets.token_urlsafe(32)
        try:
            grant = db.refresh_oauth_token(
                _token_hash(p.get("refresh_token", "")),
                p["client_id"],
                p["resource"],
                p.get("scope"),
                _token_hash(access),
                _token_hash(refresh),
                _token_hash(downstream_token(access)),
            )
        except db.OAuthAdminLookupUnavailable:
            return invalid("temporarily_unavailable", 503)
        if not grant:
            return invalid("invalid_grant")
        return jsonify(
            access_token=access,
            refresh_token=refresh,
            token_type="Bearer",
            expires_in=300,
            scope=grant["scope"],
        )
    if p.get("grant_type") != "authorization_code":
        return invalid("unsupported_grant_type")
    if p.get("resource") != current_app.config["OAUTH_RESOURCE"]:
        return invalid("invalid_target")
    client = current_app.config.get("OAUTH_CLIENTS", {}).get(p.get("client_id"))
    if (
        not client
        or registered_redirect(client, p.get("redirect_uri")) is None
        or not re.fullmatch(r"[A-Za-z0-9._~-]{43,128}", p.get("code_verifier", ""))
    ):
        return invalid("invalid_grant")
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(p["code_verifier"].encode()).digest())
        .decode()
        .rstrip("=")
    )
    grant_id = str(uuid.uuid4())
    access = "ola_" + secrets.token_urlsafe(32)
    refresh = "olr_" + secrets.token_urlsafe(32)
    downstream = downstream_token(access)
    try:
        grant = db.redeem_oauth_code(
            _token_hash(p.get("code", "")),
            p["client_id"],
            p["redirect_uri"],
            challenge,
            p["resource"],
            grant_id,
            _token_hash(access),
            _token_hash(downstream),
            _token_hash(refresh),
        )
    except db.OAuthAdminLookupUnavailable:
        return invalid("temporarily_unavailable", 503)
    except db.OperatorCredentialLimitReached:
        return jsonify(
            error="invalid_grant", error_description="Credential limit reached"
        ), 400
    if not grant:
        return invalid("invalid_grant")
    return jsonify(
        access_token=access,
        refresh_token=refresh,
        token_type="Bearer",
        expires_in=300,
        scope=grant["scope"],
    )


@oauth_bp.post("/oauth/introspect")
def introspect():
    secret = current_app.config.get("OAUTH_INTROSPECTION_SECRET", "")
    if len(secret) < 32 or not hmac.compare_digest(
        request.headers.get("Authorization", ""), "Bearer " + secret
    ):
        return invalid("invalid_client", 401)
    try:
        row = db.introspect_oauth_token(_token_hash(request.form.get("token", "")))
    except db.OAuthAdminLookupUnavailable:
        return invalid("temporarily_unavailable", 503)
    if not row:
        return jsonify(active=False)
    downstream = downstream_token(request.form.get("token", ""))
    if not hmac.compare_digest(_token_hash(downstream), row["downstream_hash"]):
        return jsonify(active=False)
    p = row["payload"]
    return jsonify(
        active=True,
        iss=p["issuer"],
        aud=p["resource"],
        exp=row["exp"],
        scope=p["scope"],
        community_id=p["community_id"],
        downstream_token=downstream,
    )


LABELS = {
    "formation.read": _N("Gründungsanmeldungen lesen"),
    "formation.mutate": _N("Gründungsanmeldungen einreichen"),
    "membership.read": _N("Mitgliedermutationen lesen"),
    "membership.mutate": _N("Mitgliedermutationen einreichen"),
    "metering.read": _N("Messdatenläufe lesen"),
    "metering.mutate": _N("Messdatenläufe wiederholen"),
    "billing.read": _N("Abrechnungen lesen"),
    "cases.read": _N("Rechnungsanfragen lesen"),
    "cases.mutate": _N("Rechnungsanfragen beantworten"),
    "payments.read": _N("Zahlungsabgleiche lesen"),
    "payments.mutate": _N("Zahlungsabgleiche bestätigen"),
}


def init_oauth(app):
    """OAuth is opt-in; fail startup on incomplete or unsafe configuration."""
    issuer = app.config.get("OAUTH_ISSUER") or os.environ.get("OPENLEG_OAUTH_ISSUER")
    if not issuer:
        return
    app.config.setdefault("OAUTH_ISSUER", issuer)
    for key in ("RESOURCE", "INTROSPECTION_SECRET", "DOWNSTREAM_KEY"):
        app.config.setdefault(
            "OAUTH_" + key, os.environ.get("OPENLEG_OAUTH_" + key, "")
        )
    app.config.setdefault(
        "OAUTH_CLIENTS", json.loads(os.environ.get("OPENLEG_OAUTH_CLIENTS", "{}"))
    )
    for key in ("OAUTH_ISSUER", "OAUTH_RESOURCE"):
        u = urlsplit(app.config[key])
        if (
            not u.hostname
            or u.username
            or u.password
            or u.query
            or u.fragment
            or (
                u.scheme != "https"
                and not (
                    u.scheme == "http"
                    and u.hostname in {"localhost", "127.0.0.1", "::1"}
                )
            )
        ):
            raise ValueError("OAuth URLs require HTTPS or loopback HTTP")
    if urlsplit(issuer).path:
        raise ValueError("OAuth issuer must be an origin without a trailing slash")
    for key in ("OAUTH_INTROSPECTION_SECRET",):
        if len(app.config[key]) < 32:
            raise ValueError("OAuth secrets require at least 32 random characters")
    key = app.config["OAUTH_DOWNSTREAM_KEY"]
    if (
        not isinstance(key, str)
        or not re.fullmatch(r"[0-9a-f]{64}", key)
        or len(set(key)) < 12
        or key == app.config["OAUTH_INTROSPECTION_SECRET"]
    ):
        raise ValueError("OAuth downstream key requires independent random 32-byte hex")
    for client in app.config["OAUTH_CLIENTS"].values():
        if not isinstance(client["name"], str) or not 1 <= len(client["name"]) <= 128:
            raise ValueError("OAuth client name is required")
        for uri in client["redirect_uris"]:
            u = urlsplit(uri)
            if (
                u.fragment
                # The callback adds these once; a preset copy would repeat them.
                or {k for k, _ in parse_qsl(u.query, keep_blank_values=True)}
                & RESPONSE_PARAMETERS
                or u.username
                or u.password
                or not u.hostname
                or (
                    u.scheme != "https"
                    and not (
                        u.scheme == "http"
                        and u.hostname in {"127.0.0.1", "localhost", "::1"}
                    )
                )
            ):
                raise ValueError("Unsafe OAuth redirect URI")
    app.register_blueprint(oauth_bp)
