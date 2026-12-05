# SPDX-License-Identifier: AGPL-3.0-or-later
"""Contract tests for the municipality dashboard (brand system, honest data)."""

import os
import re
from unittest.mock import MagicMock, patch


def _client(config_overrides=None):
    with (
        patch.dict(
            os.environ,
            {
                "DATABASE_URL": "postgresql://x:x@localhost/x",
                "REDIS_URL": "memory://",
                "APP_BASE_URL": "http://localhost:5003",
                "PUBLIC_SITE_URL": "https://openleg.ch",
            },
        ),
        patch("database.is_db_available", return_value=True),
        patch("database.init_db", return_value=True),
        patch("database._connection_pool", MagicMock()),
    ):
        from app import create_app

        app = create_app(config_overrides, load_environment=False)
        return app.test_client()


class TestGemeindeDashboardDemo:
    def test_demo_route_renders(self):
        client = _client()
        resp = client.get("/gemeinde/dashboard/demo")
        assert resp.status_code == 200
        assert "Baden" in resp.get_data(as_text=True)

    def test_no_tailwind_cdn(self):
        client = _client()
        html = client.get("/gemeinde/dashboard/demo").get_data(as_text=True)
        assert "cdn.tailwindcss.com" not in html

    def test_uses_built_stylesheet_and_product_shell(self):
        client = _client()
        html = client.get("/gemeinde/dashboard/demo").get_data(as_text=True)
        assert "/static/css/openleg.css" in html
        assert "Dashboard" in html
        assert "site-footer" not in html

    def test_no_raw_status_enum(self):
        client = _client()
        html = client.get("/gemeinde/dashboard/demo").get_data(as_text=True)
        assert "onboarding_status" not in html
        assert "Status: pending" not in html
        assert "Status: active" not in html

    def test_no_invented_dso_fallback(self):
        client = _client()
        html = client.get("/gemeinde/dashboard/demo").get_data(as_text=True)
        assert "EKZ" not in html

    def test_invite_link_uses_municipality_subdomain(self):
        client = _client()
        html = client.get("/gemeinde/dashboard/demo").get_data(as_text=True)
        assert "baden.openleg.ch" in html

    def test_open_checklist_items_are_actionable(self):
        client = _client()
        html = client.get("/gemeinde/dashboard/demo").get_data(as_text=True)
        # every open next step links somewhere concrete
        assert 'href="https://openleg.ch/leg-gruenden"' in html
        assert "hallo@openleg.ch" in html

    def test_demo_shows_demo_stats_not_hardcoded_zeros(self):
        client = _client()
        html = client.get("/gemeinde/dashboard/demo").get_data(as_text=True)
        assert "42" in html
        assert ">0<" not in html.replace(" ", "")

    def test_solar_score_links_to_methodology(self):
        client = _client()
        html = client.get("/gemeinde/dashboard/demo").get_data(as_text=True)
        tile = re.search(r"Solarnutzung.*?</div>", html, re.DOTALL)
        assert tile
        assert 'href="https://openleg.ch/rangliste/methodik"' in tile.group(0)
        assert "Formel und Datengrenzen ansehen" in tile.group(0)

    def test_energy_score_shows_weighting_and_links_to_methodology(self):
        client = _client()
        html = client.get("/gemeinde/dashboard/demo").get_data(as_text=True)
        tile = re.search(r"Energiewende-Score.*?</div>", html, re.DOTALL)
        assert tile
        assert 'href="https://openleg.ch/rangliste/methodik"' in tile.group(0)
        assert (
            "Gewichtung: Solar 30 Prozent, Elektroautos 20 Prozent, erneuerbare "
            "Heizungen 25 Prozent, erneuerbare Produktion 25 Prozent." in tile.group(0)
        )


class TestGemeindeDashboardEmptyState:
    def test_anonymous_dashboard_shows_access_request(self):
        client = _client()
        with patch("database.get_municipality", return_value=None):
            resp = client.get("/gemeinde/dashboard")
        html = resp.get_data(as_text=True)
        assert resp.status_code == 200
        assert 'action="/gemeinde/access/request"' in html
        assert "cdn.tailwindcss.com" not in html


class TestGemeindeDashboardInviteLink:
    def test_invite_link_without_subdomain_follows_the_apps_configured_base_url(self):
        client = _client(
            config_overrides={
                "APP_BASE_URL": "http://from-config.example",
                "SECRET_KEY": "x",
                "RATELIMIT_STORAGE_URI": "memory://",
            }
        )
        with client.session_transaction() as sess:
            sess["municipality_id"] = 1
            sess["municipality_claim_id"] = 21
        with (
            patch(
                "database.get_municipality",
                return_value={
                    "municipality_id": 1,
                    "subdomain": "",
                    "approved_claim_id": 21,
                },
            ),
            patch("database.get_stats", return_value={}),
        ):
            html = client.get("/gemeinde/dashboard").get_data(as_text=True)

        invite_link = re.search(
            r'<input\b[^>]*\bid="invite-link"[^>]*\bvalue="([^"]*)"', html
        )
        assert invite_link
        assert invite_link.group(1) == "http://from-config.example?lang=de-CH"


class TestGemeindeDashboardInterest:
    def test_dashboard_shows_exact_aggregate_demand_without_personal_rows(self):
        client = _client()
        with client.session_transaction() as sess:
            sess["municipality_id"] = 1
            sess["municipality_claim_id"] = 21
        municipality_row = {
            "id": 1,
            "approved_claim_id": 21,
            "name": "Riedholz",
            "bfs_number": 2554,
            "subdomain": "riedholz",
            "onboarding_status": "active",
        }
        with (
            patch("database.get_municipality", return_value=municipality_row),
            patch("database.get_stats", return_value={}),
            patch("database.get_municipality_profile", return_value={}),
            patch(
                "database.get_municipality_interest_summary",
                return_value={
                    "verified_total": 7,
                    "last_30_days": 3,
                    "has_solar": 2,
                    "address_problems": 1,
                    "roles": {"owner": 4, "tenant": 3},
                },
            ),
        ):
            html = client.get("/gemeinde/dashboard").get_data(as_text=True)

        visible = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html))
        assert "7 bestätigte Interessierte" in visible
        assert "3 in den letzten 30 Tagen" in visible
        assert "2 mit Solaranlage" in visible
        assert "1 offene Adresszuordnung" in visible
        assert "Eigentümer/in" in visible and "Mieter/in" in visible
        assert "example.ch" not in visible
