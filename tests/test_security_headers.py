# SPDX-License-Identifier: AGPL-3.0-or-later
"""Header and cookie posture, audited and pinned (#526).

The audit table is in the PR. Pins fail when a header is dropped or a cookie
flag loosens. Intentional exceptions carry their reason here:

- Scripts use per-response nonces. The only external scripts are GA4 from
  ``www.googletagmanager.com`` and cookieless Matomo from ``stats.openleg.ch``,
  each enabled by deployment configuration. Styles load from this origin.
- ``img-src`` allows local assets, data images such as payment QR codes, and
  ``tile.openstreetmap.org`` for the address map in ``address_intake.js``.
  GA4 measurement images can use ``www.googletagmanager.com``,
  ``www.google-analytics.com`` and ``region1.google-analytics.com``.
  Matomo can send image beacons to ``stats.openleg.ch``.
- ``force_https`` follows the configured ``APP_BASE_URL`` scheme, so local
  HTTP deployments stay servable; ``SESSION_COOKIE_SECURE`` derives the same
  way with an explicit environment override.
- ``Referrer-Policy: strict-origin-when-cross-origin`` is Talisman's default;
  private invoice surfaces additionally pin ``no-referrer`` (their own tests).
- OAuth consent adds only the selected registered callback origin to
  ``form-action``. Callbacks with IP literals that CSP cannot match use a
  separate browser navigation.
"""

import re
from html.parser import HTMLParser
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlsplit

import pytest
from flask import render_template

import tenant
from tests.test_csp_styles import inline_style_violations


def _make_app(**overrides):
    with (
        mock.patch("database.is_db_available", return_value=True),
        mock.patch("database.init_db", return_value=True),
        mock.patch("database.get_stats", return_value={"total_buildings": 0}),
        mock.patch("database.seed_default_tenant", return_value=True),
    ):
        import app as app_module

        config = {
            "TESTING": True,
            "SECRET_KEY": "header-posture-key",
            "APP_BASE_URL": "http://localhost:5003",
            "RATELIMIT_STORAGE_URI": "memory://",
            "MATOMO_SITE_ID": "",
            **overrides,
        }
        return app_module.create_app(
            config, load_environment=False, check_database=False
        )


@pytest.fixture(scope="module")
def client():
    application = _make_app()
    with application.test_client() as test_client:
        yield test_client


_SECURITY_HEADERS = (
    "X-Frame-Options",
    "X-Content-Type-Options",
    "Content-Security-Policy",
    "Referrer-Policy",
)

_PROJECT_ROOT = Path(__file__).resolve().parents[1]
_GA4_LOADER = "https://www.googletagmanager.com/gtag/js?id="
_MATOMO_LOADER = "https://stats.openleg.ch/matomo.js"

_ANALYTICS_ORIGINS = {
    "https://www.googletagmanager.com",
    "https://stats.openleg.ch",
}

_RESOURCE_LINK_RELS = {
    "apple-touch-icon",
    "dns-prefetch",
    "icon",
    "manifest",
    "modulepreload",
    "preconnect",
    "prefetch",
    "preload",
    "stylesheet",
}

# Consume standalone comments and strings without treating their contents as URLs.
_CSS_ASSET = re.compile(
    r"""
    @import(?:\s|/\*.*?\*/)*(?P<import_url>"[^"]*"|'[^']*')
    | \burl\(\s*(?P<function_url>"[^"]*"|'[^']*'|[^'")\s]+)\s*\)
    | /\*.*?\*/ | "(?:\\.|[^"\\])*" | '(?:\\.|[^'\\])*'
    """,
    re.IGNORECASE | re.VERBOSE | re.DOTALL,
)


def _csp_sources(csp, directive_name):
    for directive in csp.split(";"):
        parts = directive.split()
        if parts and parts[0] == directive_name:
            return set(parts[1:])
    return set()


def _css_assets(css, start_line=1):
    for match in _CSS_ASSET.finditer(css):
        url = match["import_url"] or match["function_url"]
        if url:
            yield start_line + css.count("\n", 0, match.start()), url.strip("\"'")


class _HTMLAssets(HTMLParser):
    def __init__(self, page_url="", *, allowed_scripts=(), svg=False):
        super().__init__()
        self.external_assets = []
        self.analytics_scripts = set()
        self.allowed_scripts = allowed_scripts
        self.page = urlsplit(page_url)
        self.svg = svg
        self.in_style = False

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        line = self.getpos()[0]
        if tag == "link":
            rels = (attributes.get("rel") or "").lower().split()
            # Keep checking every literal link in source templates.
            if not self.page.netloc or _RESOURCE_LINK_RELS.intersection(rels):
                self._check_url(attributes.get("href"), line)
        if tag == "style":
            self.in_style = True

        self._check_url(attributes.get("src"), line, script=tag == "script")
        self._check_url(attributes.get("poster"), line)
        if tag == "object":
            self._check_url(attributes.get("data"), line)
        if self.svg or tag in {"image", "use"}:
            self._check_url(attributes.get("href"), line)
            self._check_url(attributes.get("xlink:href"), line)
        if srcset := attributes.get("srcset"):
            for url in re.findall(r"(?:^|,)\s*((?:https?:)?//[^\s,]+)", srcset):
                self._check_url(url, line)
        if self.svg:
            for value in attributes.values():
                if value:
                    self._check_css(value)
        elif style := attributes.get("style"):
            self._check_css(style)

    def handle_endtag(self, tag):
        if tag == "style":
            self.in_style = False

    def handle_data(self, data):
        if self.in_style:
            self._check_css(data)

    def _check_css(self, css):
        for line, url in _css_assets(css, self.getpos()[0]):
            self._check_url(url, line)

    def _check_url(self, url, line, *, script=False):
        if script and url in self.allowed_scripts:
            self.analytics_scripts.add(url)
            return
        if url and (parts := urlsplit(url)).netloc:
            origin = f"{parts.scheme or self.page.scheme}://{parts.netloc}"
            if origin != f"{self.page.scheme}://{self.page.netloc}":
                self.external_assets.append((line, url))


def _parse_markup(markup, **options):
    parser = _HTMLAssets(**options)
    parser.feed(markup)
    parser.close()
    return parser


def _source_asset_offenders(root):
    # Source templates contain the literal loader and the GA4 Jinja placeholder.
    # Rendered tests check which scripts the settings enable.
    template_scripts = {_GA4_LOADER + "{{ ga4_id }}", _MATOMO_LOADER}
    paths = (root / "templates").rglob("*.html")
    static = root / "static"
    offenders = []
    for path in sorted([*paths, *static.rglob("*.css"), *static.rglob("*.svg")]):
        source = path.read_text(encoding="utf-8")
        if path.suffix == ".css":
            assets = [
                (line, url) for line, url in _css_assets(source) if urlsplit(url).netloc
            ]
        else:
            assets = _parse_markup(
                source,
                allowed_scripts=template_scripts if path.suffix == ".html" else (),
                svg=path.suffix == ".svg",
            ).external_assets
        offenders.extend(
            f"{path.relative_to(root)}:{line}: {url}" for line, url in assets
        )
    return offenders


def test_source_assets_load_from_this_origin_or_analytics():
    offenders = _source_asset_offenders(_PROJECT_ROOT)
    assert not offenders, "\n".join(offenders)


@pytest.mark.parametrize(
    "path, markup",
    [
        ("static/css/openleg.css", '@import "{url}";'),
        ("static/css/jetbrains-mono.css", '@font-face {{src: url("{url}");}}'),
        (
            "static/images/openleg-logo.svg",
            '<svg><style>@import "{url}";</style></svg>',
        ),
        ("static/images/nested/logo.svg", '<svg><image xlink:href="{url}"/></svg>'),
    ],
)
def test_source_guard_flags_external_css_and_svg_assets(tmp_path, path, markup):
    url = "https://assets.example.invalid/test"
    asset = tmp_path / path
    asset.parent.mkdir(parents=True)
    asset.write_text(markup.format(url=url), encoding="utf-8")

    assert _source_asset_offenders(tmp_path) == [f"{path}:1: {url}"]


@pytest.fixture
def local_asset_render(monkeypatch):
    monkeypatch.delenv("GA4_MEASUREMENT_ID", raising=False)
    monkeypatch.setattr(
        tenant,
        "get_tenant_config",
        lambda *args, **kwargs: tenant.DEFAULT_TENANT.copy(),
    )


def _rendered_assets(client, path, allowed_scripts=()):
    response = client.get(path, base_url=client.application.config["APP_BASE_URL"])
    assert response.status_code == 200
    parser = _parse_markup(
        response.text, page_url=response.request.url, allowed_scripts=allowed_scripts
    )
    offenders = [f"{path}:{line}: {url}" for line, url in parser.external_assets]
    assert not offenders, "\n".join(offenders)
    style_violations = inline_style_violations(response.text)
    assert not style_violations, "\n".join(
        f"{path}:{item}" for item in style_violations
    )
    return parser.analytics_scripts


@pytest.mark.parametrize(
    "path",
    [
        "/",
        "/gemeinde/profil/261",
        "/leg-kalkulator",
        "/login",
        "/dashboard",
        "/dashboard/demo",
        "/utility/login",
        "/utility/register",
    ],
)
def test_rendered_pages_load_assets_from_this_origin(
    client, municipality_profile_with_solar, local_asset_render, path
):
    assert _rendered_assets(client, path) == set()


@pytest.mark.parametrize("ga4_id", ["", "G-TEST123"], ids=["ga4-off", "ga4-on"])
@pytest.mark.parametrize("matomo_site_id", ["", "1"], ids=["matomo-off", "matomo-on"])
def test_rendered_homepage_loads_only_configured_analytics_scripts(
    local_asset_render, monkeypatch, ga4_id, matomo_site_id
):
    monkeypatch.setenv("GA4_MEASUREMENT_ID", ga4_id)
    application = _make_app(MATOMO_SITE_ID=matomo_site_id)
    expected = set()
    if ga4_id:
        expected.add(_GA4_LOADER + ga4_id)
    if matomo_site_id:
        expected.add(_MATOMO_LOADER)

    assert _rendered_assets(application.test_client(), "/", expected) == expected


@pytest.mark.parametrize(
    "markup, url",
    [
        ('<script src="{url}"></script>', _GA4_LOADER + "G-OTHER"),
        ('<script src="{url}"></script>', _MATOMO_LOADER + "?extra=1"),
        ('<link rel="stylesheet" href="{url}">', _GA4_LOADER + "G-TEST123"),
        ('<style>@font-face {{src: url("{url}");}}</style>', _MATOMO_LOADER),
        ('<img src="{url}">', _MATOMO_LOADER),
    ],
)
def test_analytics_exception_is_only_for_exact_script_sources(markup, url):
    parser = _parse_markup(
        markup.format(url=url),
        page_url="http://localhost:5003/",
        allowed_scripts={_GA4_LOADER + "G-TEST123", _MATOMO_LOADER},
    )

    assert parser.external_assets == [(1, url)]


def test_unconfigured_analytics_script_is_external():
    parser = _parse_markup(
        f'<script src="{_MATOMO_LOADER}"></script>', page_url="http://localhost:5003/"
    )

    assert parser.external_assets == [(1, _MATOMO_LOADER)]


def test_homepage_loads_local_map_and_brand_assets(client):
    response = client.get("/")
    assert response.status_code == 200
    assert 'href="/static/vendor/leaflet-1.9.4/leaflet.css"' in response.text
    assert 'src="/static/vendor/leaflet-1.9.4/leaflet.js"' in response.text
    assert 'href="/static/css/jetbrains-mono.css"' in response.text


@pytest.mark.parametrize(
    "asset",
    [
        "leaflet-1.9.4/leaflet.css",
        "leaflet-1.9.4/leaflet.js",
        "leaflet-1.9.4/images/layers-2x.png",
        "leaflet-1.9.4/images/layers.png",
        "leaflet-1.9.4/images/marker-icon-2x.png",
        "leaflet-1.9.4/images/marker-icon.png",
        "leaflet-1.9.4/images/marker-shadow.png",
        "leaflet-1.9.4/LICENSE",
        "chart.js-4.6.2/chart.umd.min.js",
        "chart.js-4.6.2/LICENSE",
        "chart.js-4.6.2/LICENSE-kurkle-color",
        "jetbrains-mono-5.3.0/jetbrains-mono-latin-400-normal.woff2",
        "jetbrains-mono-5.3.0/jetbrains-mono-latin-500-normal.woff2",
        "jetbrains-mono-5.3.0/jetbrains-mono-latin-700-normal.woff2",
        "jetbrains-mono-5.3.0/LICENSE",
    ],
)
def test_vendored_asset_is_served(client, asset):
    path = f"static/vendor/{asset}"
    response = client.get(f"/{path}")
    assert response.status_code == 200
    assert response.data == (Path(__file__).resolve().parents[1] / path).read_bytes()
    assert response.data


class TestHeadersOnEverySurface:
    """One representative response per surface class carries the full set."""

    @pytest.mark.parametrize(
        "path",
        [
            "/",  # public marketing
            "/leg-kalkulator",  # public calculator page
            "/api/v1/municipalities",  # public API
            "/health",  # infrastructure
        ],
    )
    def test_security_headers_are_present(self, client, path):
        response = client.get(path)
        for header in _SECURITY_HEADERS:
            assert header in response.headers, f"{path} misses {header}"

    @pytest.mark.parametrize("path", ["/", "/?token=synthetic"])
    @pytest.mark.parametrize(
        "directive, source",
        [
            ("object-src", "'none'"),
            ("base-uri", "'self'"),
            ("form-action", "'self'"),
            ("frame-ancestors", "'none'"),
        ],
    )
    def test_csp_restricts_objects_base_urls_forms_and_framing(
        self, client, path, directive, source
    ):
        response = client.get(path)
        assert response.status_code == 200
        assert response.content_security_policy[directive] == source
        assert response.headers["X-Frame-Options"] == "DENY"

    def test_csp_keeps_script_sources_narrow(self, client):
        response = client.get("/")
        csp = response.headers["Content-Security-Policy"]
        script_sources = _csp_sources(csp, "script-src")
        nonces = {source for source in script_sources if source.startswith("'nonce-")}
        assert len(nonces) == 1
        assert script_sources - nonces == {"'self'", *_ANALYTICS_ORIGINS}

    def test_img_src_allows_only_local_images_tiles_and_analytics(self, client):
        response = client.get("/")
        csp = response.headers["Content-Security-Policy"]
        assert _csp_sources(csp, "img-src") == {
            "'self'",
            "data:",
            "https://tile.openstreetmap.org",
            "https://www.google-analytics.com",
            "https://region1.google-analytics.com",
            *_ANALYTICS_ORIGINS,
        }


@pytest.mark.parametrize(
    "callback, form_action",
    [
        (
            "https://client.example:8443/callback?registered=yes",
            "'self' https://client.example:8443",
        ),
        (
            "http://127.0.0.1:8765/callback?registered=yes",
            "'self' http://127.0.0.1:8765",
        ),
        ("http://[::1]:8765/callback?registered=yes", "'self'"),
        # Browsers normalize these IPv4 aliases, so they use the Refresh path.
        ("https://127.1:8765/callback?registered=yes", "'self'"),
        ("https://0x7f.0.0.1:8765/callback?registered=yes", "'self'"),
        # A percent-encoded host also navigates to its normalized form.
        ("https://%6Cocalhost:8765/callback?registered=yes", "'self'"),
        # A loopback URI registered without a port, used on the host's port.
        ("http://127.0.0.1:8765/callback", "'self' http://127.0.0.1:8765"),
        ("http://localhost:6299/callback", "'self' http://localhost:6299"),
        ("http://[::1]:8765/callback", "'self'"),
    ],
)
def test_oauth_consent_allows_only_its_registered_callback(
    monkeypatch, callback, form_action
):
    import oauth_server

    parts = urlsplit(callback)
    registered = (
        callback
        if parts.query
        else parts._replace(netloc=parts.netloc.rsplit(":", 1)[0]).geturl()
    )

    application = _make_app(
        OAUTH_ISSUER="https://auth.example",
        OAUTH_RESOURCE="https://mcp.example/mcp",
        OAUTH_INTROSPECTION_SECRET="s" * 64,
        OAUTH_DOWNSTREAM_KEY="0123456789abcdef" * 4,  # gitleaks:allow
        OAUTH_CLIENTS={
            "client": {
                "name": "Test client",
                "redirect_uris": [registered, "https://other.example/callback"],
            }
        },
    )
    monkeypatch.setattr(
        oauth_server.formation_wizard,
        "get_user_communities",
        lambda building: [{"community_id": "example", "name": "Example"}],
    )
    monkeypatch.setattr(oauth_server, "_admin_for", lambda community, building: True)
    monkeypatch.setattr(oauth_server.db, "save_oauth_code", lambda *args: None)
    client = application.test_client()
    with client.session_transaction() as state:
        state["dashboard_building_id"] = "admin"
        state["dashboard_csrf_token"] = "csrf"
    fields = {
        "client_id": "client",
        "redirect_uri": callback,
        "response_type": "code",
        "scope": "community:example billing.read",
        "resource": "https://mcp.example/mcp",
        "state": "test-state",
        "code_challenge": "a" * 43,
        "code_challenge_method": "S256",
    }
    # Exercise both the standard and private-response CSP on the consent page.
    # "state" is a sensitive query parameter, so the standard case omits it.
    standard = {key: value for key, value in fields.items() if key != "state"}
    for query in (standard, {**fields, "token": "synthetic"}):
        consent = client.get("/oauth/authorize", query_string=query)
        assert consent.status_code == 200
        assert '<form method="post">' in consent.text
        assert consent.content_security_policy.form_action == form_action
        assert consent.content_security_policy.frame_ancestors == "'none'"
        assert consent.headers["X-Frame-Options"] == "DENY"

    for decision in ("approve", "deny"):
        result = client.post(
            "/oauth/authorize",
            data={
                **fields,
                "decision": decision,
                "csrf_token": "csrf",
                "capabilities": "billing.read",
            },
        )
        assert result.content_security_policy.form_action == "'self'"
        if form_action == "'self'":
            assert result.status_code == 200
            prefix = "0; url="
            assert result.headers["Refresh"].startswith(prefix)
            location = result.headers["Refresh"].removeprefix(prefix)
        else:
            assert result.status_code == 302
            location = result.location
        assert location.startswith(callback + ("&" if parts.query else "?"))
        query = parse_qs(urlsplit(location).query)
        assert query["state"] == ["test-state"]
        if decision == "approve":
            assert query["code"][0].startswith("olc_")
        else:
            assert query["error"] == ["access_denied"]

    invalid = client.get(
        "/oauth/authorize",
        query_string={**fields, "redirect_uri": "https://unregistered.example/cb"},
    )
    assert invalid.status_code == 400
    assert invalid.content_security_policy.form_action == "'self'"


class TestCookielessMatomoTracking:
    """The product app tracks cookieless, like the public site (#562)."""

    def test_csp_allows_the_tracker_subdomain_for_scripts_and_connects(self, client):
        csp = client.get("/").headers["Content-Security-Policy"]
        tracker = {"https://stats.openleg.ch"}
        assert tracker <= _csp_sources(csp, "script-src")
        assert tracker <= _csp_sources(csp, "connect-src")

    def test_the_tracker_is_absent_while_the_site_id_is_unset(self, client):
        rendered = client.get("/").get_data(as_text=True)

        assert "matomo.js" not in rendered
        assert "stats.openleg.ch" not in rendered

    def test_a_configured_site_id_renders_the_cookieless_tracker(self):
        application = _make_app(MATOMO_SITE_ID="1")
        rendered = application.test_client().get("/").get_data(as_text=True)

        assert "https://stats.openleg.ch/matomo.js" in rendered
        assert "['disableCookies']" in rendered
        assert "['setDoNotTrack', true]" in rendered
        assert "['setSiteId', '1']" in rendered
        assert "https://stats.openleg.ch/matomo.php" in rendered

    def test_the_dashboard_shell_carries_the_tracker_too(self):
        application = _make_app(MATOMO_SITE_ID="1")

        with application.test_request_context("/dashboard"):
            rendered = render_template("product_base.html", matomo_site_id="1")
        assert "matomo.js" in rendered

    def test_a_malformed_site_id_refuses_to_build_the_app(self):
        with pytest.raises(ValueError, match="positive integer"):
            _make_app(MATOMO_SITE_ID="1'];alert(1)//")


class TestSessionCookieFlags:
    def test_config_defaults_are_the_intended_posture(self):
        import app_config

        config = app_config.build_config(
            {
                "APP_BASE_URL": "https://openleg.ch",
                "SECRET_KEY": "synthetic-cookie-key-with-32-characters",
            }
        )
        assert config["SESSION_COOKIE_HTTPONLY"] is True
        assert config["SESSION_COOKIE_SAMESITE"] == "Lax"
        assert config["SESSION_COOKIE_SECURE"] is True

    def test_secure_cookie_env_override_wins(self):
        import app_config

        config = app_config.build_config(
            {
                "APP_BASE_URL": "https://openleg.ch",
                "SESSION_COOKIE_SECURE": "false",
                "SECRET_KEY": "synthetic-cookie-key-with-32-characters",
            }
        )
        assert config["SESSION_COOKIE_SECURE"] is False

    def test_http_base_url_does_not_force_secure_flag(self):
        import app_config

        config = app_config.build_config({"APP_BASE_URL": "http://localhost:5003"})
        assert config["SESSION_COOKIE_SECURE"] is False

    def test_session_cookie_is_httponly_and_samesite_lax(self):
        application = _make_app()
        client = application.test_client()

        with client.session_transaction() as state:
            state["dashboard_building_id"] = "b1"

        page = client.get("/livez")
        assert page.status_code == 200
        assert application.config["SESSION_COOKIE_HTTPONLY"] is True
        assert application.config["SESSION_COOKIE_SAMESITE"] == "Lax"
        set_cookie = getattr(client, "_cookies", {})
        assert set_cookie, "a session cookie must have been set by the request"
        for cookie in set_cookie.values():
            if cookie.key == "session":
                assert cookie.http_only is True, "the session cookie must be HttpOnly"
                assert cookie.same_site == "Lax", (
                    "the session cookie must be SameSite=Lax"
                )

    def test_https_base_url_marks_the_session_cookie_secure(self):
        application = _make_app(APP_BASE_URL="https://openleg.ch")
        client = application.test_client()

        with client.session_transaction() as state:
            state["dashboard_building_id"] = "b1"

        client.get("/livez")
        jar = getattr(client, "_cookies", {})
        assert jar, "a session cookie must have been set by the request"
        for cookie in jar.values():
            if cookie.key == "session":
                assert cookie.secure, "the session cookie must be Secure on https"
