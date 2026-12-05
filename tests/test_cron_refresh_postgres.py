# SPDX-License-Identifier: AGPL-3.0-or-later
"""Canton selection through the cron HTTP route and real profile storage."""

import io
import json
import os
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest.mock import patch

import psycopg2
import psycopg2.pool
import pytest
import requests

from tests import test_interest_postgres
from tests.native_environment import isolated_environment

interest_database = test_interest_postgres.interest_database

pytestmark = pytest.mark.integration


def _response(content, *, json_body=False):
    response = requests.Response()
    response.status_code = 200
    response._content = json.dumps(content).encode() if json_body else content.encode()
    response.encoding = "utf-8"
    return response


@pytest.fixture
def refresh_web(interest_database, monkeypatch):
    environment = {
        "DATABASE_URL": os.environ["DATABASE_URL"],
        "REDIS_URL": os.environ.get("REDIS_URL", ""),
    }
    with patch.dict(os.environ, isolated_environment(environment), clear=True):
        import app
        import public_data

        csv = (
            "BFS_NR;GEMEINDENAME;KANTON;anteil_dachflaechen_solar;anteil_ev;"
            "anteil_erneuerbar_heizen;stromverbrauch_mwh;erneuerbare_produktion_mwh\n"
            "99971;Synthetic OW;OW;30;10;20;100;40\n"
            "99972;Synthetic ZH;ZH;35;12;25;120;50\n"
        )

        def get(url, **kwargs):
            if url == public_data.ENERGIE_REPORTER_URL:
                return _response(
                    {
                        "result": {
                            "resources": [
                                {
                                    "format": "CSV",
                                    "url": "https://data.example.invalid/reporter.csv",
                                }
                            ]
                        }
                    },
                    json_body=True,
                )
            if url == public_data.SONNENDACH_URL:
                return _response({"result": {"resources": []}}, json_body=True)
            assert url == "https://data.example.invalid/reporter.csv"
            return _response(csv)

        monkeypatch.setattr(requests, "get", get)
        monkeypatch.setattr(
            requests,
            "post",
            lambda *args, **kwargs: _response(
                {"results": {"bindings": []}}, json_body=True
            ),
        )
        yield app.create_app(
            {
                "TESTING": True,
                "SECRET_KEY": "synthetic-refresh",
                "APP_BASE_URL": "http://localhost",
                "PUBLIC_SITE_URL": "http://localhost",
                "RATELIMIT_STORAGE_URI": "memory://",
                "CRON_SECRET": "synthetic-cron-secret",
            },
            load_environment=False,
            check_database=False,
        )


def test_refresh_cron_persists_only_the_requested_canton(
    refresh_web, interest_database
):
    response = refresh_web.test_client().post(
        "/api/cron/refresh-public-data?canton=OW",
        headers={"X-Cron-Secret": "synthetic-cron-secret"},
    )

    assert response.status_code == 200, response.text
    assert response.json["kanton"] == "OW"
    assert response.json["municipalities"] == 1
    assert interest_database.get_municipality_profile(99971)["name"] == "Synthetic OW"
    assert interest_database.get_municipality_profile(99972) is None


def test_refresh_cron_rejects_an_unknown_canton(refresh_web, interest_database):
    response = refresh_web.test_client().post(
        "/api/cron/refresh-public-data?canton=XX",
        headers={"X-Cron-Secret": "synthetic-cron-secret"},
    )

    assert response.status_code == 400
    assert response.json == {"error": "invalid_canton"}
    assert interest_database.get_municipality_profile(99971) is None


@pytest.mark.parametrize(
    "bindings",
    [
        None,
        [],
        [
            {
                "category": {"value": "H7"},
                "total": {"value": "25"},
                "grid": {"value": "10"},
            }
        ],
        [{"category": {"value": "H4"}, "total": {"value": "25"}}],
        [{"category": {"value": "H4"}, "grid": {"value": "10"}}],
        [
            {
                "category": {"value": "H4"},
                "total": {"value": "25"},
                "grid": {"value": "NaN"},
            }
        ],
        [
            {
                "category": {"value": "H4"},
                "total": {"value": "1000000"},
                "grid": {"value": "12"},
            }
        ],
    ],
    ids=[
        "elcom_failure",
        "empty",
        "missing_h4",
        "missing_grid",
        "missing_total",
        "nonfinite_grid",
        "tariff_write_failed",
    ],
)
def test_profile_keeps_last_good_value_gap_until_elcom_recovers(
    refresh_web, interest_database, monkeypatch, bindings
):
    assert interest_database.save_municipality_profile(
        {
            "bfs_number": 99971,
            "name": "Previous name",
            "kanton": "OW",
            "leg_value_gap_chf": 180,
        }
    )

    def elcom_response(*args, **kwargs):
        if bindings is None:
            raise requests.ConnectionError
        return _response({"results": {"bindings": bindings}}, json_body=True)

    monkeypatch.setattr(requests, "post", elcom_response)
    client = refresh_web.test_client()
    profile_url = "/api/v1/municipalities/99971"
    assert client.get(profile_url).json["leg_value_gap_stale"] is None

    def refresh():
        response = client.post(
            "/api/cron/refresh-public-data?canton=OW",
            headers={"X-Cron-Secret": "synthetic-cron-secret"},
        )
        assert response.status_code == 200, response.text
        return client.get(profile_url).json

    profile = refresh()
    assert profile["leg_value_gap_chf"] == 180
    assert profile["leg_value_gap_stale"] is True
    assert profile["name"] == "Synthetic OW"

    bindings = [
        {"category": {"value": "H4"}, "total": {"value": "25"}, "grid": {"value": "12"}}
    ]
    profile = refresh()
    assert profile["leg_value_gap_chf"] == 216
    assert profile["leg_value_gap_stale"] is False


def test_total_source_outage_marks_existing_value_gap_stale(
    refresh_web, interest_database, monkeypatch
):
    import public_data

    assert interest_database.save_municipality_profile(
        {
            "bfs_number": 99971,
            "name": "Previous name",
            "kanton": "OW",
            "leg_value_gap_chf": 180,
            "data_sources": {"last_refresh": "2026-11-01T00:00:00+00:00"},
        }
    )

    def unavailable(*args, **kwargs):
        raise requests.ConnectionError

    monkeypatch.setattr(requests, "get", unavailable)
    monkeypatch.setattr(requests, "post", unavailable)
    assert public_data.refresh_municipality(99971)["persistence"] == "skipped"
    assert public_data.refresh_municipality(99972)["persistence"] == "skipped"

    client = refresh_web.test_client()
    profile = client.get("/api/v1/municipalities/99971").json
    assert profile["leg_value_gap_chf"] == 180
    assert profile["leg_value_gap_stale"] is True
    assert profile["name"] == "Previous name"
    assert client.get("/api/v1/municipalities/99972").status_code == 404
    assert interest_database.get_municipality_profile(99971)["data_sources"] == {
        "last_refresh": "2026-11-01T00:00:00+00:00",
        "leg_value_gap_stale": True,
    }


def test_refresh_cron_defaults_to_the_tenants_canton(refresh_web, interest_database):
    assert interest_database.upsert_tenant(
        "obwalden", {"kanton_code": "OW", "city_name": "Synthetic OW"}
    )
    response = refresh_web.test_client().post(
        "/api/cron/refresh-public-data",
        base_url="http://obwalden.openleg.ch",
        headers={"X-Cron-Secret": "synthetic-cron-secret"},
    )

    assert response.status_code == 200, response.text
    assert response.json["kanton"] == "OW"
    assert interest_database.get_municipality_profile(99971)["kanton"] == "OW"


def test_refresh_cron_persists_installed_capacity_from_the_reporter_archive(
    refresh_web, interest_database, monkeypatch
):
    import public_data

    content = io.BytesIO()
    with zipfile.ZipFile(content, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(
            "energyreporter_municipality_latest.csv",
            "bfs_nr,municipality,canton,electric_car_share,solar_potential_usage,"
            "solar_power_installed_kwp,renewable_heating_share,"
            "elec_consumption_mwh_per_year,renelec_production_mwh_per_year\n"
            "99971,Synthetic OW,OW,0.125,0.25,1200,0.5,400,150\n",
        )
    previous_get = requests.get

    def get(url, **kwargs):
        if url == public_data.ENERGIE_REPORTER_URL:
            return _response(
                {
                    "result": {
                        "resources": [
                            {
                                "format": "ZIP",
                                "url": "https://data.example.invalid/energyreporter_latest.zip",
                            }
                        ]
                    }
                },
                json_body=True,
            )
        if url == "https://data.example.invalid/energyreporter_latest.zip":
            response = requests.Response()
            response.status_code = 200
            response._content = content.getvalue()
            response._content_consumed = True
            return response
        return previous_get(url, **kwargs)

    monkeypatch.setattr(requests, "get", get)
    response = refresh_web.test_client().post(
        "/api/cron/refresh-public-data?canton=OW",
        headers={"X-Cron-Secret": "synthetic-cron-secret"},
    )

    assert response.status_code == 200, response.text
    profile = interest_database.get_municipality_profile(99971)
    assert profile["solar_installed_kwp"] == 1200
    assert profile["solar_potential_pct"] == 25
    assert profile["ev_share_pct"] == 12.5
    assert profile["electricity_consumption_mwh"] == 400


def test_refresh_preserves_installed_capacity_during_reporter_outage(
    refresh_web, interest_database, monkeypatch
):
    import public_data

    assert interest_database.save_municipality_profile(
        {
            "bfs_number": 99971,
            "name": "Synthetic OW",
            "kanton": "OW",
            "solar_installed_kwp": 1200,
        }
    )

    def get(url, **kwargs):
        if url in (
            public_data.ENERGIE_REPORTER_URL,
            public_data.ENERGIE_REPORTER_ARCHIVE_URL,
        ):
            response = _response("unavailable reporter")
            response.status_code = 503
            return response
        if url == public_data.SONNENDACH_URL:
            return _response(
                {
                    "result": {
                        "resources": [
                            {
                                "format": "CSV",
                                "url": "https://data.example.invalid/solar.csv",
                            }
                        ]
                    }
                },
                json_body=True,
            )
        assert url == "https://data.example.invalid/solar.csv"
        return _response(
            "MunicipalityNumber,Scenario1_RoofsOnly_PotentialSolarElectricity_GWh\n"
            "99971,1.25\n"
        )

    monkeypatch.setattr(requests, "get", get)

    result = public_data.refresh_municipality(99971)

    assert result["sources"]["energie_reporter"] == "fetch_failed"
    assert result["sources"]["sonnendach"] == "ok"
    assert (
        interest_database.get_municipality_profile(99971)["solar_installed_kwp"] == 1200
    )


@pytest.fixture
def stale_gap_client(refresh_web, monkeypatch):
    import municipality_profile

    monkeypatch.setitem(municipality_profile.PILOT_MUNICIPALITIES, "baden", 99971)
    bindings = [
        {"category": {"value": "H4"}, "total": {"value": "25"}, "grid": {"value": "10"}}
    ]
    monkeypatch.setattr(
        requests,
        "post",
        lambda *args, **kwargs: _response(
            {"results": {"bindings": bindings}}, json_body=True
        ),
    )
    client = refresh_web.test_client()
    cron = "/api/cron/refresh-public-data?canton=OW"
    headers = {"X-Cron-Secret": "synthetic-cron-secret"}
    assert client.post(cron, headers=headers).json["municipalities"] == 1
    profile = client.get("/api/v1/municipalities/99971").json
    assert profile["leg_value_gap_chf"] == 180
    assert profile["leg_value_gap_stale"] is False

    del bindings[0]["grid"]
    assert client.post(cron, headers=headers).json["municipalities"] == 1
    return client


@pytest.mark.parametrize(
    ("method", "path", "kwargs"),
    [
        ("get", "/api/v1/municipalities/99971/leg-potential", {}),
        ("post", "/api/v1/leg/value-gap", {"json": {"bfs_number": 99971}}),
    ],
    ids=["potential", "custom"],
)
def test_invalid_tariff_makes_calculation_unavailable(
    stale_gap_client, method, path, kwargs
):
    response = getattr(stale_gap_client, method)(path, **kwargs)

    assert response.status_code == 404
    assert response.json["error"] == "No usable H4 tariff found"


@pytest.mark.parametrize(
    "path",
    [
        "/gemeinde/profil/99971",
        "/pilotgemeinde/baden",
        "/gemeinde/verzeichnis?kanton=OW",
    ],
    ids=["profile", "pilot", "directory"],
)
def test_pages_label_retained_leg_amount(stale_gap_client, path):
    response = stale_gap_client.get(path)

    assert response.status_code == 200
    assert "CHF 180" in response.text
    assert "Veraltet" in response.text
    if "verzeichnis" not in path:
        assert "Modellierte Projektion - Nicht verfügbar" in response.text
        assert 'data-evidence-tier="modelled"' not in response.text


def test_cron_outage_marks_existing_profiles_in_the_requested_canton(
    refresh_web, interest_database, monkeypatch
):
    for bfs, canton in ((99971, "OW"), (99972, "ZH")):
        assert interest_database.save_municipality_profile(
            {
                "bfs_number": bfs,
                "name": f"Synthetic {canton}",
                "kanton": canton,
                "leg_value_gap_chf": 180,
                "data_sources": {"leg_value_gap_stale": False},
            }
        )

    def unavailable(*args, **kwargs):
        raise requests.ConnectionError

    monkeypatch.setattr(requests, "get", unavailable)
    monkeypatch.setattr(requests, "post", unavailable)
    client = refresh_web.test_client()
    response = client.post(
        "/api/cron/refresh-public-data?canton=OW",
        headers={"X-Cron-Secret": "synthetic-cron-secret"},
    )

    assert response.status_code == 200
    assert response.json["municipalities"] == 0
    ow = client.get("/api/v1/municipalities/99971").json
    zh = client.get("/api/v1/municipalities/99972").json
    assert ow["leg_value_gap_chf"] == zh["leg_value_gap_chf"] == 180
    assert ow["leg_value_gap_stale"] is True
    assert zh["leg_value_gap_stale"] is False


def test_cron_reports_failed_upsert_and_marks_retained_gap_stale(
    refresh_web, interest_database, monkeypatch
):
    import public_data

    assert interest_database.save_municipality_profile(
        {
            "bfs_number": 99971,
            "name": "Previous name",
            "kanton": "OW",
            "leg_value_gap_chf": 180,
            "data_sources": {"leg_value_gap_stale": False},
        }
    )
    monkeypatch.setattr(
        public_data,
        "fetch_energie_reporter",
        lambda: [{"bfs_number": 99971, "name": "X" * 256, "kanton": "OW"}],
    )
    client = refresh_web.test_client()
    response = client.post(
        "/api/cron/refresh-public-data?canton=OW",
        headers={"X-Cron-Secret": "synthetic-cron-secret"},
    )

    assert response.status_code == 200
    assert response.json["municipalities"] == 0
    assert {"bfs": 99971, "error": "profile_write_failed"} in response.json["errors"]
    profile = client.get("/api/v1/municipalities/99971").json
    assert profile["name"] == "Previous name"
    assert profile["leg_value_gap_chf"] == 180
    assert profile["leg_value_gap_stale"] is True


@pytest.mark.parametrize("surface", ["api", "directory"])
def test_leg_gap_sort_ranks_highest_known_value_before_nulls(
    refresh_web, interest_database, surface
):
    for bfs, name, amount in (
        (99971, "Synthetic high gap", 180),
        (99972, "Synthetic unknown gap", None),
        (99973, "Synthetic lower gap", 50),
    ):
        assert interest_database.save_municipality_profile(
            {
                "bfs_number": bfs,
                "name": name,
                "kanton": "OW",
                "leg_value_gap_chf": amount,
            }
        )
    client = refresh_web.test_client()

    if surface == "api":
        response = client.get(
            "/api/v1/rankings?kanton=OW&metric=leg_value_gap_chf&limit=1"
        )
        assert response.status_code == 200
        assert [p["bfs_number"] for p in response.json["rankings"]] == [99971]
    else:
        response = client.get(
            "/gemeinde/verzeichnis?kanton=OW&sort=leg_value_gap_chf&limit=1"
        )
        assert response.status_code == 200
        assert "Synthetic high gap" in response.text
        assert "Synthetic unknown gap" not in response.text
        assert "Synthetic lower gap" not in response.text


@pytest.mark.parametrize("surface", ["municipalities", "rankings", "directory"])
def test_leg_gap_order_by_surface(refresh_web, interest_database, surface):
    for bfs, name, amount in (
        (99971, "Synthetic high gap", 180),
        (99972, "Synthetic unknown gap", None),
        (99973, "Synthetic lower gap", 90),
    ):
        assert interest_database.save_municipality_profile(
            {
                "bfs_number": bfs,
                "name": name,
                "kanton": "OW",
                "leg_value_gap_chf": amount,
            }
        )
    client = refresh_web.test_client()

    if surface == "municipalities":
        response = client.get("/api/v1/municipalities?order_by=leg_value_gap_chf")
        assert response.status_code == 200
        assert [
            profile["leg_value_gap_chf"] for profile in response.json["municipalities"]
        ] == [90, 180, None]
    elif surface == "rankings":
        response = client.get("/api/v1/rankings?kanton=OW&metric=leg_value_gap_chf")
        assert response.status_code == 200
        assert [
            profile["leg_value_gap_chf"] for profile in response.json["rankings"]
        ] == [180, 90, None]
    else:
        response = client.get("/gemeinde/verzeichnis?kanton=OW&sort=leg_value_gap_chf")
        assert response.status_code == 200
        assert (
            response.text.index("Synthetic high gap")
            < response.text.index("Synthetic lower gap")
            < response.text.index("Synthetic unknown gap")
        )


@pytest.fixture
def legacy_nan_gap(interest_database):
    for bfs, amount in ((99971, None), (99972, 180)):
        assert interest_database.save_municipality_profile(
            {
                "bfs_number": bfs,
                "name": f"Synthetic {bfs}",
                "kanton": "OW",
                "leg_value_gap_chf": amount,
            }
        )
    with interest_database.get_connection() as conn, conn.cursor() as cur:
        cur.execute(
            """
            UPDATE municipality_profiles
            SET leg_value_gap_chf = 'NaN'::numeric,
                data_sources = '{"leg_value_gap_stale": true}'::jsonb
            WHERE bfs_number = 99971
            """
        )


def test_legacy_nan_gap_is_unavailable_before_refresh(refresh_web, legacy_nan_gap):
    client = refresh_web.test_client()
    page = client.get("/gemeinde/profil/99971")
    assert page.status_code == 200
    assert "Modellierte Projektion - Nicht verfügbar" in page.text
    assert "CHF nan/Jahr" not in page.text

    profile = client.get("/api/v1/municipalities/99971")
    assert profile.status_code == 200
    assert (
        json.loads(profile.text, parse_constant=pytest.fail)["leg_value_gap_chf"]
        is None
    )


def test_legacy_nan_gap_ranks_after_known_amount(refresh_web, legacy_nan_gap):
    rankings = refresh_web.test_client().get(
        "/api/v1/rankings?kanton=OW&metric=leg_value_gap_chf&limit=1"
    )
    assert rankings.status_code == 200
    results = json.loads(rankings.text, parse_constant=pytest.fail)["rankings"]
    assert [row["bfs_number"] for row in results] == [99972]
    assert results[0]["leg_value_gap_chf"] == 180


@pytest.mark.parametrize("reporter_available", [True, False])
def test_failed_elcom_refresh_clears_stored_nan(
    refresh_web, interest_database, legacy_nan_gap, monkeypatch, reporter_available
):
    import public_data

    reporter = (
        [{"bfs_number": 99971, "name": "Synthetic OW", "kanton": "OW"}]
        if reporter_available
        else None
    )
    monkeypatch.setattr(public_data, "fetch_elcom_tariffs", lambda *_: None)
    public_data.refresh_municipality(
        99971, _energie_reporter=reporter, _sonnendach=None
    )
    with interest_database.get_connection() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT leg_value_gap_chf FROM municipality_profiles WHERE bfs_number = 99971"
        )
        assert cur.fetchone()["leg_value_gap_chf"] is None


@pytest.mark.parametrize("nonfinite", [float("nan"), float("inf"), float("-inf")])
def test_profile_writes_store_nonfinite_value_gap_as_null(interest_database, nonfinite):
    profile = {
        "bfs_number": 99971,
        "name": "Synthetic OW",
        "kanton": "OW",
        "leg_value_gap_chf": nonfinite,
    }

    def stored_gap():
        with interest_database.get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT leg_value_gap_chf FROM municipality_profiles WHERE bfs_number = 99971"
            )
            return cur.fetchone()["leg_value_gap_chf"]

    assert interest_database.save_municipality_profile(profile)
    assert stored_gap() is None
    assert interest_database.save_municipality_profile(
        {**profile, "leg_value_gap_chf": 180}
    )
    assert interest_database.save_municipality_profile(profile)
    assert stored_gap() is None


@pytest.mark.parametrize(
    "metadata",
    [None, [None, {"leg_value_gap_stale": True}]],
    ids=["json_null", "legacy_array"],
)
def test_legacy_metadata_is_readable_before_and_after_stale_update(
    refresh_web, interest_database, monkeypatch, metadata
):
    import public_data

    assert interest_database.save_municipality_profile(
        {
            "bfs_number": 99971,
            "name": "Previous name",
            "kanton": "OW",
            "leg_value_gap_chf": 180,
        }
    )
    with interest_database.get_connection() as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE municipality_profiles SET data_sources = %s::jsonb WHERE bfs_number = %s",
            (json.dumps(metadata), 99971),
        )
    client = refresh_web.test_client()
    url = "/api/v1/municipalities/99971"
    assert client.get(url).json["leg_value_gap_stale"] is None

    monkeypatch.setattr(public_data, "fetch_energie_reporter", lambda: None)
    monkeypatch.setattr(public_data, "fetch_sonnendach_municipal", lambda: None)
    response = client.post(
        "/api/cron/refresh-public-data?canton=OW",
        headers={"X-Cron-Secret": "synthetic-cron-secret"},
    )
    assert response.status_code == 200
    assert interest_database.get_municipality_profile(99971)["data_sources"] == {
        "leg_value_gap_stale": True,
    }
    profile = client.get(url).json
    assert profile["leg_value_gap_stale"] is True
    assert profile["leg_value_gap_chf"] == 180


@pytest.mark.parametrize("full_outage", [False, True], ids=["upsert", "stale_only"])
def test_legacy_zero_is_unavailable_and_cleared_on_refresh(
    refresh_web, interest_database, monkeypatch, full_outage
):
    import municipality_profile
    import public_data

    for bfs, amount in ((99971, None), (99972, 0)):
        assert interest_database.save_municipality_profile(
            {
                "bfs_number": bfs,
                "name": f"Legacy {bfs}",
                "kanton": "OW",
                "leg_value_gap_chf": amount,
                "data_sources": {"elcom": True, "leg_value_gap_stale": True},
            }
        )
    monkeypatch.setitem(municipality_profile.PILOT_MUNICIPALITIES, "baden", 99972)
    client = refresh_web.test_client()
    profile_url = "/api/v1/municipalities/99972"
    assert client.get(profile_url).json["leg_value_gap_chf"] is None
    assert (
        interest_database.search_municipality_profiles("Legacy 99972")[0][
            "leg_value_gap_chf"
        ]
        is None
    )
    rankings = client.get("/api/v1/rankings?kanton=OW&metric=leg_value_gap_chf")
    assert [p["bfs_number"] for p in rankings.json["rankings"]] == [99971, 99972]
    assert all(p["leg_value_gap_chf"] is None for p in rankings.json["rankings"])

    bulk = None if full_outage else []
    public_data.refresh_municipality(99972, _energie_reporter=bulk, _sonnendach=bulk)
    profile = client.get(profile_url).json
    assert profile["leg_value_gap_chf"] is None
    assert profile["leg_value_gap_stale"] is True
    with interest_database.get_connection() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT leg_value_gap_chf FROM municipality_profiles WHERE bfs_number = %s",
            (99972,),
        )
        assert cur.fetchone()["leg_value_gap_chf"] is None
    for path in (
        "/gemeinde/profil/99972",
        "/pilotgemeinde/baden",
        "/gemeinde/verzeichnis?kanton=OW",
    ):
        response = client.get(path)
        assert response.status_code == 200
        assert "CHF 0" not in response.text
        assert "Veraltet" not in response.text


def test_genuine_rounded_zero_survives_stale_refreshes(
    refresh_web, interest_database, monkeypatch
):
    import public_data

    tariff = {
        "bfs_number": 99971,
        "year": 2026,
        "category": "H4",
        "grid_rp_kwh": 0.0001,
        "total_rp_kwh": 25,
    }
    monkeypatch.setattr(public_data, "fetch_elcom_tariffs", lambda *_: [tariff])
    public_data.refresh_municipality(99971, _energie_reporter=[], _sonnendach=[])
    assert interest_database.get_municipality_profile(99971)["leg_value_gap_chf"] == 0

    monkeypatch.setattr(public_data, "fetch_elcom_tariffs", lambda *_: None)
    for bulk in ([], None):
        public_data.refresh_municipality(
            99971, _energie_reporter=bulk, _sonnendach=bulk
        )
        profile = interest_database.get_municipality_profile(99971)
        assert profile["leg_value_gap_chf"] == 0
        assert profile["data_sources"]["leg_value_gap_stale"] is True


@pytest.mark.parametrize(
    "other_canton_row", ["", "99972;Synthetic ZH;ZH;35;12;25;120;50\n"]
)
def test_canton_falls_back_when_reporter_discovers_no_local_profiles(
    refresh_web, interest_database, monkeypatch, other_canton_row
):
    for bfs, canton in ((99971, "OW"), (99972, "ZH")):
        assert interest_database.save_municipality_profile(
            {
                "bfs_number": bfs,
                "name": f"Synthetic {canton}",
                "kanton": canton,
                "leg_value_gap_chf": 180,
                "data_sources": {"leg_value_gap_stale": False},
            }
        )
    get = requests.get
    calls = []

    def reporter_without_ow(url, **kwargs):
        if url == "https://data.example.invalid/reporter.csv":
            return _response(
                "BFS_NR;GEMEINDENAME;KANTON;anteil_dachflaechen_solar;anteil_ev;"
                "anteil_erneuerbar_heizen;stromverbrauch_mwh;erneuerbare_produktion_mwh\n"
                + other_canton_row
            )
        return get(url, **kwargs)

    def empty_elcom(url, *, data, **kwargs):
        calls.append(data["query"])
        return _response({"results": {"bindings": []}}, json_body=True)

    monkeypatch.setattr(requests, "get", reporter_without_ow)
    monkeypatch.setattr(requests, "post", empty_elcom)
    client = refresh_web.test_client()
    response = client.post(
        "/api/cron/refresh-public-data?canton=OW",
        headers={"X-Cron-Secret": "synthetic-cron-secret"},
    )

    assert response.status_code == 200
    assert response.json["energie_reporter_records"] == 0
    assert len(calls) == 1
    assert "/municipality/99971>" in calls[0]
    ow = client.get("/api/v1/municipalities/99971").json
    zh = client.get("/api/v1/municipalities/99972").json
    assert ow["leg_value_gap_chf"] == zh["leg_value_gap_chf"] == 180
    assert ow["leg_value_gap_stale"] is True
    assert zh["leg_value_gap_stale"] is False


def test_refresh_and_calculators_choose_first_usable_operator(
    refresh_web, interest_database, monkeypatch
):
    import public_data

    tariffs = [
        {
            "bfs_number": 99971,
            "year": 2026,
            "operator_name": operator,
            "category": "H4",
            "total_rp_kwh": 25,
            "grid_rp_kwh": grid,
        }
        for operator, grid in (("Alpha", None), ("Bravo", 10), ("Zulu", 12))
    ]
    monkeypatch.setattr(public_data, "fetch_elcom_tariffs", lambda *_: tariffs)
    result = public_data.refresh_municipality(99971)
    assert result["value_gap"]["annual_savings_chf"] == 180
    profile = interest_database.get_municipality_profile(99971)
    assert profile["leg_value_gap_chf"] == 180
    assert profile["data_sources"]["leg_value_gap_stale"] is False

    client = refresh_web.test_client()
    potential = client.get("/api/v1/municipalities/99971/leg-potential")
    custom = client.post("/api/v1/leg/value-gap", json={"bfs_number": 99971})
    assert potential.status_code == custom.status_code == 200
    assert potential.json["annual_savings_chf"] == 180
    assert custom.json["annual_savings_per_household"] == 180


def test_backfilled_tariff_supplies_profile_and_pilot_without_a_stored_amount(
    refresh_web, interest_database, monkeypatch
):
    import cache
    import municipality_profile

    cached = {}

    def clear_prefix(prefix):
        for key in list(cached):
            if key.startswith(prefix):
                del cached[key]

    monkeypatch.setattr(cache, "cache_get", cached.get)
    monkeypatch.setattr(
        cache, "cache_set", lambda key, value, **kwargs: cached.update({key: value})
    )
    monkeypatch.setattr(cache, "cache_clear_prefix", clear_prefix)
    monkeypatch.setitem(municipality_profile.PILOT_MUNICIPALITIES, "baden", 99971)
    assert interest_database.save_municipality_profile(
        {
            "bfs_number": 99971,
            "name": "Synthetic OW",
            "kanton": "OW",
            "data_sources": {"leg_value_gap_stale": True},
        }
    )
    client = refresh_web.test_client()
    paths = ("/gemeinde/profil/99971", "/pilotgemeinde/baden")
    for path in paths:
        assert "Modellierte Projektion - Nicht verfügbar" in client.get(path).text
    assert any(key.startswith("municipality-profile:99971:") for key in cached)

    bindings = [
        {"category": {"value": "H4"}, "total": {"value": "25"}, "grid": {"value": "10"}}
    ]
    monkeypatch.setattr(
        requests,
        "post",
        lambda *args, **kwargs: _response(
            {"results": {"bindings": bindings}}, json_body=True
        ),
    )
    response = client.post(
        "/api/cron/backfill-elcom",
        headers={"X-Cron-Secret": "synthetic-cron-secret"},
    )
    assert response.status_code == 200
    assert response.json["saved"] == 1
    assert (
        interest_database.get_municipality_profile(99971)["leg_value_gap_chf"] is None
    )
    potential = client.get("/api/v1/municipalities/99971/leg-potential")
    assert potential.json["annual_savings_chf"] == 180
    for path in paths:
        response = client.get(path)
        assert response.status_code == 200
        assert "CHF 180" in response.text
        assert "Veraltet" not in response.text


def test_late_profile_cache_write_cannot_hide_backfilled_tariff(
    refresh_web, interest_database, monkeypatch
):
    import redis

    import cache

    redis_url = os.environ.get("REDIS_URL")
    if not redis_url:
        pytest.skip("requires Redis REDIS_URL")

    bfs = 99971
    assert interest_database.save_municipality_profile(
        {"bfs_number": bfs, "name": "Synthetic OW", "kanton": "OW"}
    )
    bindings = [
        {"category": {"value": "H4"}, "total": {"value": "25"}, "grid": {"value": "10"}}
    ]
    monkeypatch.setattr(
        requests,
        "post",
        lambda *args, **kwargs: _response(
            {"results": {"bindings": bindings}}, json_body=True
        ),
    )
    path = f"/gemeinde/profil/{bfs}"
    prefix = f"municipality-profile:{bfs}:"
    write_pending = Event()
    resume_write = Event()
    cache_set = cache.cache_set

    def pause_first_profile_cache_write(key, value, **kwargs):
        if key.startswith(prefix) and not write_pending.is_set():
            write_pending.set()
            assert resume_write.wait(timeout=10)
        cache_set(key, value, **kwargs)

    with redis.Redis.from_url(redis_url) as redis_client:
        monkeypatch.setattr(cache, "_redis_client", redis_client)
        monkeypatch.setattr(cache, "KEY_PREFIX", "openleg:late-backfill-test:")
        monkeypatch.setattr(cache, "cache_set", pause_first_profile_cache_write)
        try:
            with ThreadPoolExecutor(max_workers=1) as workers:
                first = workers.submit(refresh_web.test_client().get, path)
                try:
                    assert write_pending.wait(timeout=5)
                    backfill = refresh_web.test_client().post(
                        "/api/cron/backfill-elcom",
                        headers={"X-Cron-Secret": "synthetic-cron-secret"},
                    )
                    assert backfill.status_code == 200
                    assert backfill.json["saved"] == 1
                finally:
                    resume_write.set()
                before = first.result(timeout=5)
                assert before.status_code == 200
                assert "Modellierte Projektion - Nicht verfügbar" in before.text

            assert redis_client.keys(f"{cache.KEY_PREFIX}{prefix}*")
            after = refresh_web.test_client().get(path)
            assert after.status_code == 200
            assert "CHF 180/Jahr" in after.text
        finally:
            cache.cache_clear_prefix(prefix)


@pytest.mark.parametrize("failure", ["duplicate", "rounded-to-zero", "omitted-key"])
def test_refresh_calculates_only_from_usable_persisted_rows(
    refresh_web, interest_database, monkeypatch, failure
):
    import public_data

    tariff = {
        "bfs_number": 99971,
        "year": 2026,
        "category": "H4",
        "operator_name": "Previous",
        "grid_rp_kwh": 12,
        "total_rp_kwh": 25,
    }
    tariffs = [tariff]
    monkeypatch.setattr(public_data, "fetch_elcom_tariffs", lambda *_: tariffs)
    public_data.refresh_municipality(99971, _energie_reporter=[], _sonnendach=[])
    assert interest_database.get_municipality_profile(99971)["leg_value_gap_chf"] == 216

    tariffs[:] = {
        "duplicate": [dict(tariff, grid_rp_kwh=10), dict(tariff, grid_rp_kwh=None)],
        "rounded-to-zero": [dict(tariff, grid_rp_kwh=0.00001)],
        "omitted-key": [dict(tariff, operator_name="New", grid_rp_kwh=None)],
    }[failure]
    result = public_data.refresh_municipality(
        99971, _energie_reporter=[], _sonnendach=[]
    )

    assert result["sources"]["elcom"]["saved"] == len(tariffs)
    assert result["value_gap"] == {"annual_savings_chf": 216, "stale": True}
    client = refresh_web.test_client()
    saved = client.get("/api/v1/municipalities/99971").json
    assert saved["leg_value_gap_chf"] == 216
    assert saved["leg_value_gap_stale"] is True
    expected_status = 200 if failure == "omitted-key" else 404
    assert (
        client.get("/api/v1/municipalities/99971/leg-potential").status_code
        == expected_status
    )
    assert (
        client.post("/api/v1/leg/value-gap", json={"bfs_number": 99971}).status_code
        == expected_status
    )


def test_partial_canton_discovery_refreshes_omitted_profiles_once(
    refresh_web, interest_database, monkeypatch
):
    import public_data

    for bfs, canton in ((99971, "OW"), (99972, "ZH"), (99973, "OW")):
        assert interest_database.save_municipality_profile(
            {
                "bfs_number": bfs,
                "name": f"Synthetic {bfs}",
                "kanton": canton,
                "leg_value_gap_chf": 180,
                "data_sources": {"leg_value_gap_stale": False},
            }
        )
    calls = []

    def unavailable_elcom(bfs, year):
        calls.append(bfs)

    monkeypatch.setattr(public_data, "fetch_elcom_tariffs", unavailable_elcom)
    client = refresh_web.test_client()
    response = client.post(
        "/api/cron/refresh-public-data?canton=OW",
        headers={"X-Cron-Secret": "synthetic-cron-secret"},
    )

    assert response.status_code == 200
    assert response.json["energie_reporter_records"] == 1
    assert calls == [99971, 99973]
    omitted = client.get("/api/v1/municipalities/99973").json
    assert omitted["leg_value_gap_chf"] == 180
    assert omitted["leg_value_gap_stale"] is True
    other_canton = client.get("/api/v1/municipalities/99972").json
    assert other_canton["leg_value_gap_stale"] is False


@pytest.mark.parametrize(
    ("rows", "refresh_amount"),
    [
        ([("Alpha", "H4b", 10), ("Zulu", "H4", 12)], 180),
        ([("Zulu", "H4", 12), ("Alpha", "H4", 10)], 216),
    ],
    ids=["operator-first-refresh", "database-tie"],
)
def test_refresh_and_calculators_keep_base_h4_orders(
    refresh_web, interest_database, monkeypatch, rows, refresh_amount
):
    import public_data

    tariffs = [
        {
            "bfs_number": 99971,
            "year": 2026,
            "operator_name": operator,
            "category": category,
            "total_rp_kwh": 25,
            "grid_rp_kwh": grid,
        }
        for operator, category, grid in rows
    ]
    monkeypatch.setattr(public_data, "fetch_elcom_tariffs", lambda *_: tariffs)
    public_data.refresh_municipality(99971)

    # Base reads selected the first H4 in get_elcom_tariffs order.
    first, *_ = interest_database.get_elcom_tariffs(99971, year=2026)
    assert first["operator_name"] == "Zulu"
    client = refresh_web.test_client()
    potential = client.get("/api/v1/municipalities/99971/leg-potential")
    custom = client.post("/api/v1/leg/value-gap", json={"bfs_number": 99971})
    assert potential.status_code == custom.status_code == 200
    assert potential.json["annual_savings_chf"] == 216
    assert custom.json["annual_savings_per_household"] == 216

    profile = interest_database.get_municipality_profile(99971)
    assert profile["leg_value_gap_chf"] == refresh_amount
    assert profile["data_sources"]["leg_value_gap_stale"] is False
    page = client.get("/gemeinde/profil/99971")
    assert page.status_code == 200
    assert "CHF 216/Jahr" in page.text
    assert 'data-source-marker="leg-reduction"' in page.text


@pytest.mark.parametrize("grid_fee", [10, 20], ids=["same-amount", "changed-amount"])
def test_failed_profile_write_rolls_back_tariffs_and_hides_breakdown(
    refresh_web, monkeypatch, grid_fee
):
    import municipality_profile
    import public_data

    monkeypatch.setitem(municipality_profile.PILOT_MUNICIPALITIES, "baden", 99971)
    tariff = {
        "bfs_number": 99971,
        "year": 2026,
        "category": "H4",
        "grid_rp_kwh": 10,
        "total_rp_kwh": 25,
    }
    monkeypatch.setattr(public_data, "fetch_elcom_tariffs", lambda *_: [tariff])
    client = refresh_web.test_client()
    cron = "/api/cron/refresh-public-data?canton=OW"
    headers = {"X-Cron-Secret": "synthetic-cron-secret"}
    assert client.post(cron, headers=headers).json["municipalities"] == 1
    profile_path = "/gemeinde/profil/99971"
    pilot_path = "/pilotgemeinde/baden"
    assert 'data-source-marker="leg-reduction"' in client.get(profile_path).text
    assert "Wie wir diesen Wert herleiten" in client.get(pilot_path).text

    tariff["grid_rp_kwh"] = grid_fee
    monkeypatch.setattr(
        public_data,
        "fetch_energie_reporter",
        lambda: [{"bfs_number": 99971, "name": "X" * 256, "kanton": "OW"}],
    )
    assert {"bfs": 99971, "error": "profile_write_failed"} in client.post(
        cron, headers=headers
    ).json["errors"]
    potential = client.get("/api/v1/municipalities/99971/leg-potential")
    assert potential.json["annual_savings_chf"] == 180

    for path in (profile_path, pilot_path):
        response = client.get(path)
        assert response.status_code == 200
        assert "CHF 180" in response.text
        assert "Veraltet" in response.text
        assert 'data-evidence-tier="modelled"' not in response.text
        assert 'data-source-marker="leg-reduction"' not in response.text
        assert "Wie wir diesen Wert herleiten" not in response.text


def test_overlapping_refreshes_commit_tariff_and_profile_together(
    refresh_web, interest_database, monkeypatch
):
    import public_data

    bfs = 99971
    tariff = {"year": 2026, "category": "H4", "total_rp_kwh": 35}
    grid_fee = 5

    def fetch(bfs_number, year):
        return [dict(tariff, bfs_number=bfs_number, grid_rp_kwh=grid_fee)]

    monkeypatch.setattr(public_data, "fetch_elcom_tariffs", fetch)

    def refresh(bfs_number=bfs):
        return public_data.refresh_municipality(
            bfs_number, _energie_reporter=[], _sonnendach=[]
        )

    refresh()
    a_wrote_tariff = Event()
    resume_a = Event()
    save = interest_database.save_elcom_tariffs_with_readback

    def pause_after_tariff_write(rows, **kwargs):
        saved = save(rows, **kwargs)
        if rows[0]["grid_rp_kwh"] == 10:
            a_wrote_tariff.set()
            assert resume_a.wait(timeout=20)
        return saved

    monkeypatch.setattr(
        interest_database, "save_elcom_tariffs_with_readback", pause_after_tariff_write
    )
    client = refresh_web.test_client()
    profile_path = f"/api/v1/municipalities/{bfs}"
    calculator_path = f"{profile_path}/leg-potential"

    with ThreadPoolExecutor(max_workers=3) as workers:
        grid_fee = 10
        first = workers.submit(refresh)
        try:
            assert a_wrote_tariff.wait(timeout=5)
            profile_during_write = client.get(profile_path).json
            calculator_during_write = client.get(calculator_path).json
            grid_fee = 20
            second = workers.submit(refresh)
            waiting = None
            deadline = time.monotonic() + 5
            while not second.done() and time.monotonic() < deadline:
                with interest_database.get_connection() as conn, conn.cursor() as cur:
                    cur.execute("""
                        SELECT wait_event
                        FROM pg_stat_activity
                        WHERE datname = current_database() AND wait_event_type = 'Lock'
                    """)
                    waiting = cur.fetchone()
                if waiting:
                    break
                time.sleep(0.01)
            assert waiting or second.done(), "the second refresh never reached storage"
            other_municipality = workers.submit(refresh, bfs + 1)
            assert (
                other_municipality.result(timeout=5)["profile"]["bfs_number"] == bfs + 1
            )
        finally:
            resume_a.set()
        assert first.result(timeout=5)["value_gap"]["annual_savings_chf"] == 180
        assert second.result(timeout=5)["value_gap"]["annual_savings_chf"] == 360

    saved = client.get(profile_path).json
    assert saved["leg_value_gap_chf"] == 360
    assert saved["leg_value_gap_stale"] is False
    assert client.get(calculator_path).json["annual_savings_chf"] == 360
    assert profile_during_write["leg_value_gap_chf"] == 90
    assert profile_during_write["leg_value_gap_stale"] is False
    assert calculator_during_write["annual_savings_chf"] == 90
    assert waiting == {"wait_event": "advisory"}


@pytest.fixture
def profile_cache(monkeypatch):
    import redis

    import cache

    redis_url = os.environ.get("REDIS_URL")
    if not redis_url:
        pytest.skip("requires Redis REDIS_URL")

    with redis.Redis.from_url(redis_url) as redis_client:
        monkeypatch.setattr(cache, "_redis_client", redis_client)
        monkeypatch.setattr(cache, "KEY_PREFIX", "openleg:profile-outage-test:")
        try:
            yield redis_client
        finally:
            cache.cache_clear_prefix("")


@pytest.mark.parametrize("warm", [False, True], ids=["cold-cache", "warm-cache"])
@pytest.mark.parametrize(
    "error", [psycopg2.pool.PoolError, psycopg2.OperationalError, TimeoutError]
)
def test_profile_status_when_storage_is_unavailable(
    refresh_web, interest_database, profile_cache, warm, error
):
    bfs = 99998
    client = refresh_web.test_client()
    path = f"/gemeinde/profil/{bfs}"
    assert interest_database.save_municipality_profile(
        {"bfs_number": bfs, "name": "Synthetic Outage", "kanton": "OW"}
    )
    if warm:
        page = client.get(path)
        assert page.status_code == 200
        assert "Synthetic Outage" in page.text

    assert bool(profile_cache.keys(f"*municipality-profile:{bfs}:*")) is warm

    with patch.object(
        interest_database._connection_pool,
        "getconn",
        side_effect=error("synthetic pool outage"),
    ):
        response = client.get(path)

    assert response.status_code == 503
    assert "Dienst vorübergehend nicht verfügbar" in response.text


def test_unknown_profile_returns_not_found(refresh_web):
    assert refresh_web.test_client().get("/gemeinde/profil/99998").status_code == 404


@pytest.mark.usefixtures("profile_cache")
def test_deleted_profile_returns_not_found_with_warm_cache(
    refresh_web, interest_database
):
    bfs = 99998
    client = refresh_web.test_client()
    path = f"/gemeinde/profil/{bfs}"
    assert interest_database.save_municipality_profile(
        {"bfs_number": bfs, "name": "Synthetic Original", "kanton": "OW"}
    )
    assert client.get(path).status_code == 200

    with interest_database.get_connection() as conn, conn.cursor() as cur:
        cur.execute("DELETE FROM municipality_profiles WHERE bfs_number = %s", (bfs,))
        assert cur.rowcount == 1

    assert client.get(path).status_code == 404


def test_late_profile_cache_write_cannot_restore_fresh_gap(
    refresh_web, interest_database, monkeypatch
):
    import redis

    import cache
    import public_data

    redis_url = os.environ.get("REDIS_URL")
    if not redis_url:
        pytest.skip("requires Redis REDIS_URL")

    bfs = 99971
    tariff = {
        "bfs_number": bfs,
        "year": 2026,
        "category": "H4",
        "total_rp_kwh": 25,
        "grid_rp_kwh": 10,
    }
    monkeypatch.setattr(public_data, "fetch_elcom_tariffs", lambda *_: [tariff])
    with redis.Redis.from_url(redis_url) as redis_client:
        monkeypatch.setattr(cache, "_redis_client", redis_client)
        monkeypatch.setattr(cache, "KEY_PREFIX", "openleg:late-profile-test:")
        public_data.refresh_municipality(bfs, _energie_reporter=[], _sonnendach=[])

        cache_write_pending = Event()
        resume_cache_write = Event()
        cache_set = cache.cache_set

        def pause_first_profile_cache_write(key, value, **kwargs):
            if (
                key.startswith(f"municipality-profile:{bfs}:")
                and not cache_write_pending.is_set()
            ):
                cache_write_pending.set()
                assert resume_cache_write.wait(timeout=10)
            cache_set(key, value, **kwargs)

        monkeypatch.setattr(cache, "cache_set", pause_first_profile_cache_write)
        path = f"/gemeinde/profil/{bfs}"

        def get_page():
            return refresh_web.test_client().get(path)

        with ThreadPoolExecutor(max_workers=1) as workers:
            first = workers.submit(get_page)
            try:
                assert cache_write_pending.wait(timeout=5)
                monkeypatch.setattr(public_data, "fetch_elcom_tariffs", lambda *_: None)
                assert (
                    public_data.refresh_municipality(
                        bfs, _energie_reporter=None, _sonnendach=None
                    )["persistence"]
                    == "skipped"
                )
                assert (
                    interest_database.get_municipality_profile(bfs)["data_sources"][
                        "leg_value_gap_stale"
                    ]
                    is True
                )
            finally:
                resume_cache_write.set()
            assert first.result(timeout=5).status_code == 200

        assert redis_client.keys(f"{cache.KEY_PREFIX}municipality-profile:{bfs}:*")
        with patch.object(
            interest_database._connection_pool,
            "getconn",
            side_effect=psycopg2.OperationalError("synthetic pool outage"),
        ):
            assert get_page().status_code == 503
        page = get_page()
        assert page.status_code == 200
        assert "CHF 180/Jahr" in page.text
        assert "Veraltet" in page.text
        assert 'data-source-marker="leg-reduction"' not in page.text
        cache.cache_clear_prefix(f"municipality-profile:{bfs}:")


@pytest.mark.parametrize(
    ("path", "live_amount", "breakdown"),
    [
        ("/gemeinde/profil/99971", 360, 'data-source-marker="leg-reduction"'),
        ("/pilotgemeinde/baden", 540, "Wie wir diesen Wert herleiten"),
    ],
    ids=["profile", "pilot"],
)
def test_gap_pages_prefer_live_projection_until_saved_estimate_is_stale(
    refresh_web, interest_database, monkeypatch, path, live_amount, breakdown
):
    import municipality_profile
    import public_data

    bfs = 99971
    monkeypatch.setitem(municipality_profile.PILOT_MUNICIPALITIES, "baden", bfs)
    tariff = {
        "bfs_number": bfs,
        "year": 2026,
        "category": "H4",
        "total_rp_kwh": 35,
        "grid_rp_kwh": 10,
    }
    monkeypatch.setattr(public_data, "fetch_elcom_tariffs", lambda *_: [tariff])
    public_data.refresh_municipality(bfs, _energie_reporter=[], _sonnendach=[])
    assert (
        interest_database.save_elcom_tariffs(
            [
                dict(tariff, grid_rp_kwh=20),
                dict(tariff, year=2027, grid_rp_kwh=30),
                dict(tariff, year=2028, grid_rp_kwh=None),
            ]
        )
        == 3
    )

    client = refresh_web.test_client()
    fresh = client.get(path)
    assert fresh.status_code == 200
    assert f"CHF {live_amount}" in fresh.text
    assert "CHF 180" not in fresh.text
    assert "Veraltet" not in fresh.text
    assert breakdown in fresh.text

    monkeypatch.setattr(public_data, "fetch_elcom_tariffs", lambda *_: None)
    public_data.refresh_municipality(bfs, _energie_reporter=None, _sonnendach=None)
    stale = client.get(path)
    assert stale.status_code == 200
    assert "CHF 180" in stale.text
    assert f"CHF {live_amount}" not in stale.text
    assert "Veraltet" in stale.text
    assert breakdown not in stale.text
