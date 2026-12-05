# SPDX-License-Identifier: AGPL-3.0-or-later
"""HTTP contract tests for both registration routes."""

import importlib
import os
from unittest.mock import MagicMock, patch

import pytest

from tests.mail_queue_helpers import fake_queue


@pytest.fixture(scope="module")
def app_module():
    with (
        patch.dict(
            os.environ,
            {
                "DATABASE_URL": "postgresql://x:x@localhost/x",
                "REDIS_URL": "memory://",
                "CRON_SECRET": "test-cron-secret",
                "APP_BASE_URL": "http://localhost:5003",
            },
        ),
        patch("database.is_db_available", return_value=True),
        patch("database._connection_pool", MagicMock()),
    ):
        import app

        app = importlib.reload(app)
        # The limiter is shared by the whole test process; restore it so later
        # modules that rely on rate limits still get them.
        was_enabled = app.limiter.enabled if app.limiter else None
        if app.limiter:
            app.limiter.enabled = False
        yield app
        if app.limiter:
            app.limiter.enabled = was_enabled


@pytest.fixture
def registration(app_module, monkeypatch):
    jobs = fake_queue(monkeypatch)

    db = app_module.db
    for name in (
        "get_building_by_referral_code",
        "save_building",
        "save_token",
        "track_event",
        "get_referral_code",
    ):
        monkeypatch.setattr(db, name, MagicMock())

    monkeypatch.setattr(
        app_module.security_utils,
        "check_request_size",
        MagicMock(return_value=(True, None)),
    )
    monkeypatch.setattr(
        app_module.security_utils,
        "validate_email_address",
        MagicMock(return_value=(True, "user@example.ch", None)),
    )
    monkeypatch.setattr(
        app_module.security_utils,
        "validate_phone",
        MagicMock(return_value=(True, "+41791234567", None)),
    )
    monkeypatch.setattr(
        app_module.security_utils,
        "validate_building_id",
        MagicMock(return_value=(True, None)),
    )
    monkeypatch.setattr(
        app_module.security_utils,
        "validate_coordinates",
        MagicMock(return_value=(True, None)),
    )
    monkeypatch.setattr(app_module, "run_full_ml_task", MagicMock())
    monkeypatch.setattr(app_module, "find_provisional_matches", MagicMock())
    app_module.find_provisional_matches.return_value = None
    monkeypatch.setattr(
        app_module,
        "collect_building_locations",
        MagicMock(return_value=[{"lat": 47.1, "lon": 8.1, "type": "anonymous"}]),
    )
    monkeypatch.setattr(
        app_module.email_automation, "schedule_sequence_for_user", MagicMock()
    )

    application = app_module.create_app(load_environment=False)
    return application.test_client(), db, jobs


def valid_data(**updates):
    data = {
        "email": " user@example.ch ",
        "phone": " 079 123 45 67 ",
        "profile": {
            "building_id": "building-1",
            "lat": 47.1,
            "lon": 8.1,
            "address": "Badenerstrasse 1",
        },
        "consents": {
            "share_with_neighbors": True,
            "share_with_utility": True,
        },
    }
    data.update(updates)
    return data


@pytest.mark.parametrize("url", ["/api/register_anonymous", "/api/register_full"])
def test_registration_empty_json_contract(registration, url):
    client, _, _ = registration
    response = client.post(url, json={})
    assert response.status_code == 400
    assert response.get_json() == {"error": "Keine Daten empfangen."}


@pytest.mark.parametrize("url", ["/api/register_anonymous", "/api/register_full"])
def test_registration_request_size_contract(registration, app_module, url):
    client, _, _ = registration
    app_module.security_utils.check_request_size.return_value = (False, "Zu gross.")
    response = client.post(url, json=valid_data())
    assert response.status_code == 413
    assert response.get_json() == {"error": "Zu gross."}


@pytest.mark.parametrize("url", ["/api/register_anonymous", "/api/register_full"])
@pytest.mark.parametrize(
    ("case", "message"),
    [
        ("email", "Ungültige E-Mail."),
        ("phone", "Ungültige Telefonnummer."),
        ("profile", "Profildaten fehlen."),
        ("building_id", "Ungültige Gebäude-ID."),
        ("coordinates", "Ungültige Koordinaten."),
    ],
)
def test_registration_400_contracts(registration, app_module, url, case, message):
    client, _, _ = registration
    data = valid_data()
    if case == "email":
        app_module.security_utils.validate_email_address.return_value = (
            False,
            None,
            message,
        )
    elif case == "phone":
        app_module.security_utils.validate_phone.return_value = (False, None, message)
    elif case == "profile":
        data["profile"] = None
    elif case == "building_id":
        app_module.security_utils.validate_building_id.return_value = (False, message)
    elif case == "coordinates":
        app_module.security_utils.validate_coordinates.return_value = (False, message)

    response = client.post(url, json=data)
    assert response.status_code == 400
    assert response.get_json() == {"error": message}


@pytest.mark.parametrize(
    ("url", "user_type"),
    [
        ("/api/register_anonymous", "anonymous"),
        ("/api/register_full", "registered"),
    ],
)
@pytest.mark.parametrize("matched", [False, True])
def test_registration_happy_path_contract(
    registration, app_module, url, user_type, matched
):
    client, db, jobs = registration
    cluster = {"community_id": 7} if matched else None
    app_module.find_provisional_matches.return_value = cluster

    response = client.post(url, json=valid_data(referral_code=" KNOWN "))

    assert response.status_code == 200
    payload = response.get_json()
    assert set(payload) == {
        "buildings",
        "match_found",
        "verification_email_sent",
        "message",
        "referral_link",
    } | ({"cluster_info"} if matched else set())
    assert payload["match_found"] is matched
    assert payload["referral_link"] is None
    assert payload.get("cluster_info") == cluster
    db.get_building_by_referral_code.assert_not_called()
    db.save_building.assert_not_called()
    db.track_event.assert_not_called()
    assert len(jobs) == 1
    queued = jobs[0]
    assert queued["template_key"] == "building_registration"
    assert queued["email"] == "user@example.ch"
    payload = queued["public_payload"]
    assert payload["building_id"] == "building-1"
    assert payload["profile"] == {
        "lat": 47.1,
        "lon": 8.1,
        "address": "Badenerstrasse 1",
    }
    assert payload["user_type"] == user_type
    assert payload["phone"] == "+41791234567"
    assert payload["referral_code"] == "KNOWN"
    assert payload["city_id"] == "zurich"
    assert payload["roles"] == []
    assert payload["has_solar"] is None
    assert payload["presentation"] == {
        "platform_name": "OpenLEG",
        "city_name": "Zürich",
    }


@pytest.mark.parametrize("url", ["/api/register_anonymous", "/api/register_full"])
def test_registration_defers_referral_lookup(registration, url):
    client, db, jobs = registration
    response = client.post(url, json=valid_data(referral_code=" UNKNOWN "))
    assert response.status_code == 200
    db.get_building_by_referral_code.assert_not_called()
    assert jobs[0]["public_payload"]["referral_code"] == "UNKNOWN"


def test_registration_accepts_multiple_roles_without_utility_or_map_sharing(
    registration,
):
    client, _db, jobs = registration
    data = valid_data()
    data["roles"] = ["owner", "solar_producer"]
    data["has_solar"] = True
    data["consents"] = {
        "share_with_neighbors": False,
        "updates_opt_in": False,
    }

    response = client.post("/api/register_anonymous", json=data)

    assert response.status_code == 200
    saved = jobs[0]["public_payload"]
    assert saved["roles"] == ["owner", "solar_producer"]
    assert saved["has_solar"] is True
    assert saved["consents"]["share_with_neighbors"] is False
    assert saved["consents"]["share_with_utility"] is False


def test_registration_stays_hidden_until_the_emailed_link_is_opened(registration):
    client, db, jobs = registration

    response = client.post("/api/register_anonymous", json=valid_data())

    assert response.status_code == 200
    db.save_building.assert_not_called()
    db.save_token.assert_not_called()
    assert jobs[0]["email"] == "user@example.ch"
    assert jobs[0]["public_payload"]["building_id"] == "building-1"


def test_registration_fails_when_queue_cannot_persist_intake(registration, monkeypatch):
    from store import email_queue

    client, db, jobs = registration
    monkeypatch.setattr(
        email_queue,
        "schedule_public_email",
        MagicMock(side_effect=RuntimeError("queue unavailable")),
    )
    response = client.post("/api/register_full", json=valid_data())

    assert response.status_code == 503
    db.save_building.assert_not_called()
    db.save_token.assert_not_called()
    assert jobs == []
