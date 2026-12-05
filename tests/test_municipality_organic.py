# SPDX-License-Identifier: AGPL-3.0-or-later
"""Municipality onboarding product contracts."""

from pathlib import Path

from flask import Flask

import municipality
from i18n import init_app as init_i18n

ROOT = Path(__file__).resolve().parents[1]


def _client():
    app = Flask(__name__, template_folder=ROOT / "templates")
    app.config.update(TESTING=True, SECRET_KEY="municipality-test-session")
    init_i18n(app)
    app.jinja_env.globals["public_site_url"] = lambda path: f"https://openleg.ch{path}"
    app.register_blueprint(municipality.municipality_bp)
    return app.test_client()


def test_onboarding_renders_accessible_typeahead_form():
    response = _client().get("/gemeinde/onboarding")
    html = response.get_data(as_text=True)

    assert response.status_code == 200
    for control_id in ("municipality-search", "admin-email", "contact-name"):
        assert f'id="{control_id}"' in html
        assert f'for="{control_id}"' in html
    assert 'id="form-error" role="alert"' in html
    assert 'id="form-success" role="status"' in html
    assert "fetch('/gemeinde/register'" in html


def test_register_accepts_known_municipality(monkeypatch):
    monkeypatch.setattr(
        municipality.db,
        "get_municipality_profile",
        lambda bfs: {
            "bfs_number": bfs,
            "name": "Dietikon",
            "kanton": "ZH",
            "population": 29000,
        },
    )
    monkeypatch.setattr(
        municipality.security_utils,
        "validate_email_address",
        lambda email: (True, email.strip().lower(), ""),
    )
    monkeypatch.setattr(
        municipality.db, "submit_municipality_claim", lambda *_args, **_kwargs: 1
    )
    monkeypatch.setattr(municipality.db, "track_event", lambda *_args, **_kwargs: True)

    response = _client().post(
        "/gemeinde/register",
        json={"bfs_number": 261, "admin_email": "Admin@Dietikon.ch"},
    )

    assert response.status_code == 200
    assert response.get_json() == {
        "success": True,
        "message": "Falls wir Ihre Anfrage freigeben, senden wir Ihnen einen Zugangslink per E-Mail.",
    }


def test_register_rejects_unknown_municipality(monkeypatch):
    monkeypatch.setattr(municipality.db, "get_municipality_profile", lambda _bfs: None)
    monkeypatch.setattr(
        municipality.security_utils,
        "validate_email_address",
        lambda email: (True, email.strip().lower(), ""),
    )

    response = _client().post(
        "/gemeinde/register",
        json={"bfs_number": 999999, "admin_email": "info@example.ch"},
    )

    assert response.status_code == 400
    assert "Unbekannte BFS-Nummer" in response.get_json()["error"]


def test_register_rejects_invalid_email(monkeypatch):
    monkeypatch.setattr(
        municipality.security_utils,
        "validate_email_address",
        lambda _email: (False, "", "Ungültige E-Mail"),
    )

    response = _client().post(
        "/gemeinde/register",
        json={"bfs_number": 261, "admin_email": "bad-email"},
    )

    assert response.status_code == 400
    assert "Ungültige E-Mail" in response.get_json()["error"]


def test_public_municipality_profile_route_is_restored(monkeypatch):
    profile = {
        "bfs_number": 261,
        "name": "Dietikon",
        "kanton": "ZH",
        "energy_transition_score": 0,
        "pv_score_pct": 42.0,
    }
    monkeypatch.setattr(
        municipality.db, "get_municipality_profile", lambda _bfs, **kwargs: profile
    )
    monkeypatch.setattr(
        municipality.db, "get_elcom_tariffs", lambda *_args, **_kwargs: []
    )
    monkeypatch.setattr(municipality.db, "get_sonnendach_municipal", lambda _bfs: None)
    monkeypatch.setattr(municipality.db, "list_registry_entries", lambda **_kwargs: [])
    monkeypatch.setattr(
        municipality.db,
        "get_interest_count",
        lambda bfs, **_kwargs: 2 if bfs == 261 else None,
    )

    response = _client().get("/gemeinde/profil/261")
    html = response.get_data(as_text=True)

    assert response.status_code == 200
    assert "Dietikon" in html
    assert "&lt; 3 bestätigte Interessierte" in html
    assert '<img src="/rangliste/badge/261.svg?lang=de-CH"' in html
    assert "http://localhost/rangliste/badge/261.svg?lang=de-CH" in html


def test_verzeichnis_renders_empty_state_with_canonical(monkeypatch):
    monkeypatch.setattr(
        municipality.db, "get_all_municipality_profiles", lambda **_kwargs: []
    )

    class _EmptyRanking:
        @staticmethod
        def national():
            return []

    monkeypatch.setattr(
        municipality.Ranking,
        "load",
        classmethod(lambda cls, kanton=None: _EmptyRanking()),
    )

    response = _client().get("/gemeinde/verzeichnis")
    html = response.get_data(as_text=True)

    assert response.status_code == 200
    assert "Keine Gemeinden gefunden" in html
    assert 'rel="canonical" href="http://localhost/gemeinde/verzeichnis"' in html


def test_verzeichnis_filters_by_query_and_projects_ranking(monkeypatch):
    captured = {}
    profiles = [
        {
            "bfs_number": 261,
            "name": "Dietikon",
            "kanton": "ZH",
            "population": 29000,
        },
        {
            "bfs_number": 230,
            "name": "Winterthur",
            "kanton": "ZH",
            "population": 115000,
        },
    ]

    def _fake_profiles(**kwargs):
        captured.update(kwargs)
        return profiles

    monkeypatch.setattr(
        municipality.db, "get_all_municipality_profiles", _fake_profiles
    )

    class _Ranking:
        @staticmethod
        def national():
            return [
                {
                    "bfs_number": 261,
                    "rank": 7,
                    "display_score": 42.0,
                    "score_over_100": False,
                },
                {
                    "bfs_number": 230,
                    "rank": 3,
                    "display_score": 55.0,
                    "score_over_100": False,
                },
            ]

    monkeypatch.setattr(
        municipality.Ranking,
        "load",
        classmethod(lambda cls, kanton=None: _Ranking()),
    )

    response = _client().get("/gemeinde/verzeichnis?q=Diet&kanton=ZH&sort=population")
    html = response.get_data(as_text=True)

    assert captured == {
        "kanton": "ZH",
        "order_by": "population",
        "descending": False,
    }
    assert response.status_code == 200
    assert "Dietikon" in html
    assert "Winterthur" not in html
    assert "Rang 7 CH" in html
    assert "42%" in html


def test_verzeichnis_publishes_thresholded_verified_interest_and_sorts_it(
    monkeypatch,
):
    profiles = [
        {"bfs_number": 1, "name": "Nullwil", "kanton": "SO"},
        {"bfs_number": 2, "name": "Einwil", "kanton": "SO"},
        {"bfs_number": 3, "name": "Zweiwil", "kanton": "SO"},
        {"bfs_number": 2554, "name": "Riedholz", "kanton": "SO"},
    ]
    monkeypatch.setattr(
        municipality.db,
        "get_all_municipality_profiles",
        lambda **_kwargs: profiles,
    )
    monkeypatch.setattr(
        municipality.db,
        "get_interest_counts_by_bfs",
        lambda **_kwargs: {2: 1, 3: 2, 2554: 3},
    )

    class _EmptyRanking:
        @staticmethod
        def national():
            return []

    monkeypatch.setattr(
        municipality.Ranking,
        "load",
        classmethod(lambda cls, kanton=None: _EmptyRanking()),
    )

    response = _client().get("/gemeinde/verzeichnis?sort=interest")
    html = response.get_data(as_text=True)

    assert response.status_code == 200
    assert html.index("Riedholz") < html.index("Zweiwil") < html.index("Nullwil")
    # Hidden counts must not be recoverable from their relative ordering.
    assert html.index("Einwil") < html.index("Zweiwil")
    assert "3 Interessierte" in html
    assert html.count("&lt; 3 Interessierte") == 2
    assert "0 Interessierte" in html


def test_municipality_profile_states_its_assumed_consumption_from_the_calculation():
    """The savings basis shown to Gemeinden must come from the calculation's
    own output, not a hardcoded copy of it (#520)."""
    text = (ROOT / "templates" / "gemeinde" / "profil.html").read_text(encoding="utf-8")
    assert "value_gap.assumed_consumption_kwh" in text
    assumption_line = next(line for line in text.splitlines() if "Annahme:" in line)
    assert "4'500" not in assumption_line and "4500" not in assumption_line


def test_leg_kalkulator_names_its_fee_assumption():
    """The landing calculator's fee constant must be visible where the
    savings figure is read (#520)."""
    text = (ROOT / "templates" / "leg_kalkulator.html").read_text(encoding="utf-8")
    assert "2.5 Rp./kWh" in text
    assert "FEES_AND_TAXES_RP_KWH" in text
