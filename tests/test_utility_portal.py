# SPDX-License-Identifier: AGPL-3.0-or-later
"""Utility portal registration and link contracts."""

import hmac
from unittest.mock import Mock, patch

import pytest
from flask import Flask

import email_utils
import public_mail
import utility_portal
from tests.mail_queue_helpers import fake_queue

REGISTRATION = {
    "company_name": "Netz Zürich",
    "contact_name": "Ada Muster",
    "contact_email": "ada@example.ch",
    "kanton": "zh",
}


def _registration_client(monkeypatch, *, saved):
    app = Flask(__name__)
    app.config.update(APP_BASE_URL="https://openleg.example", TESTING=True)
    app.register_blueprint(utility_portal.utility_bp)

    save = Mock(return_value=saved)
    track = Mock()
    send_magic_link = Mock(return_value=True)
    jobs = fake_queue(monkeypatch)
    monkeypatch.setattr(
        utility_portal.db, "get_utility_client_by_email", Mock(return_value=None)
    )
    monkeypatch.setattr(utility_portal.db, "save_utility_client", save)
    monkeypatch.setattr(utility_portal.db, "track_event", track)
    monkeypatch.setattr(email_utils, "send_email", send_magic_link)
    monkeypatch.setattr(
        utility_portal.db, "save_utility_access_token", Mock(return_value=True)
    )
    monkeypatch.setattr(
        utility_portal.security_utils,
        "validate_email_address",
        Mock(return_value=(True, REGISTRATION["contact_email"], None)),
    )
    return app.test_client(), save, track, send_magic_link, jobs


def _post_registration(client, request_format):
    if request_format == "json":
        return client.post("/utility/register", json=REGISTRATION)
    return client.post("/utility/register", data=REGISTRATION)


@pytest.mark.parametrize("request_format", ["json", "form"])
def test_registration_stops_after_failed_persistence(monkeypatch, request_format):
    client, save, track, send_magic_link, jobs = _registration_client(
        monkeypatch, saved=False
    )

    response = _post_registration(client, request_format)

    assert response.status_code == (200 if request_format == "json" else 302)
    save.assert_not_called()
    with (
        client.application.app_context(),
        pytest.raises(RuntimeError, match="save utility"),
    ):
        public_mail.dispatch(jobs[0])
    save.assert_called_once()
    track.assert_not_called()
    send_magic_link.assert_not_called()


@pytest.mark.parametrize("request_format", ["json", "form"])
def test_registration_success_tracks_and_sends_one_link(monkeypatch, request_format):
    client, save, track, send_magic_link, jobs = _registration_client(
        monkeypatch, saved=True
    )

    response = _post_registration(client, request_format)

    if request_format == "json":
        assert response.status_code == 200
        assert response.get_json()["success"] is True
    else:
        assert response.status_code == 302
        assert response.headers["Location"].endswith("/utility/login?registered=1")
    save.assert_not_called()
    send_magic_link.assert_not_called()
    with client.application.app_context():
        assert public_mail.dispatch(jobs[0]) == "sent"
    save.assert_called_once()
    track.assert_called_once()
    send_magic_link.assert_called_once()


def test_magic_link_follows_the_apps_configured_base_url():
    app = Flask(__name__)
    app.config["APP_BASE_URL"] = "https://from-config.example"

    with (
        app.app_context(),
        patch.object(
            utility_portal.db,
            "get_utility_client_by_email",
            return_value={"client_id": "client-1"},
        ),
        patch.object(utility_portal.db, "save_utility_access_token", return_value=True),
        patch.object(public_mail.email_queue, "claim_public_dispatch"),
        patch.object(
            email_utils, "send_email", return_value=email_utils.SendOutcome.ACCEPTED
        ) as send_email,
    ):
        assert (
            public_mail.dispatch(
                {
                    "id": 1,
                    "template_key": "utility_access",
                    "email": "person@example.ch",
                }
            )
            == "sent"
        )

    send_email.assert_called_once()
    _to, _subject, body = send_email.call_args[0]
    assert "https://from-config.example/utility/access/" in body


def test_register_page_renders_the_apps_configured_base_url():
    app = Flask(__name__)
    app.config["APP_BASE_URL"] = "https://from-config.example"

    captured = {}
    with (
        app.test_request_context("/utility/register"),
        patch.object(
            utility_portal,
            "render_template",
            lambda _template, **context: captured.update(context) or "",
        ),
    ):
        utility_portal.register_page()

    assert captured["site_url"] == "https://from-config.example"


def _admin_clients_client(monkeypatch):
    monkeypatch.setenv("ADMIN_TOKEN", "admin-secret")
    app = Flask(__name__)
    app.config.update(TESTING=True)
    app.register_blueprint(utility_portal.utility_bp)
    listing = Mock(return_value=[{"client_id": "c1"}])
    monkeypatch.setattr(utility_portal.db, "get_all_utility_clients", listing)
    monkeypatch.setattr(
        utility_portal.db, "get_utility_client_stats", Mock(return_value={})
    )
    return app.test_client(), listing


def test_admin_client_listing_accepts_the_admin_header(monkeypatch):
    client, listing = _admin_clients_client(monkeypatch)

    response = client.get(
        "/utility/admin/clients", headers={"X-Admin-Token": "admin-secret"}
    )

    assert response.status_code == 200
    assert response.get_json()["clients"] == [{"client_id": "c1"}]
    listing.assert_called_once_with(status=None)


@pytest.mark.parametrize("supplied", ["", "wrong", "admin-secre", "admin-secretX"])
def test_admin_client_listing_refuses_a_wrong_token(monkeypatch, supplied):
    client, listing = _admin_clients_client(monkeypatch)

    response = client.get("/utility/admin/clients", headers={"X-Admin-Token": supplied})

    assert response.status_code == 403
    listing.assert_not_called()


def test_admin_client_listing_refuses_the_token_in_the_query_string(monkeypatch):
    """Query strings land in access logs, so the admin token only counts as a header."""
    client, listing = _admin_clients_client(monkeypatch)

    response = client.get("/utility/admin/clients?token=admin-secret")

    assert response.status_code == 403
    listing.assert_not_called()


def test_admin_client_listing_compares_the_token_in_constant_time(monkeypatch):
    client, _listing = _admin_clients_client(monkeypatch)

    with patch(
        "utility_portal.hmac.compare_digest", wraps=hmac.compare_digest
    ) as compare:
        response = client.get(
            "/utility/admin/clients", headers={"X-Admin-Token": "admin-secret"}
        )

    assert response.status_code == 200
    compare.assert_called_once()


def test_admin_client_listing_is_hidden_without_an_admin_token(monkeypatch):
    client, listing = _admin_clients_client(monkeypatch)
    monkeypatch.setenv("ADMIN_TOKEN", "")

    response = client.get("/utility/admin/clients", headers={"X-Admin-Token": ""})

    assert response.status_code == 404
    listing.assert_not_called()
