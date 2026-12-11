# SPDX-License-Identifier: AGPL-3.0-or-later
"""Token format and authorization order of the scoped utility intake routes."""

import hashlib
import logging
from datetime import UTC, datetime
from unittest.mock import Mock, call, patch

import psycopg2
import pytest
from werkzeug.exceptions import ClientDisconnected

import utility_intake
from app import create_app


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("ADMIN_TOKEN", "synthetic-admin")
    application = create_app(
        {"TESTING": True, "RATELIMIT_STORAGE_URI": "memory://"},
        load_environment=False,
        check_database=False,
    )
    return application.test_client()


def _credential(token, **changes):
    key_id, secret = utility_intake.parse_token(token)
    return {
        "id": 7,
        "key_id": key_id,
        "client_id": "grid",
        "territory": "dietikon",
        "capabilities": ["metering:e66", "metering:calculated_values"],
        "secret_hash": utility_intake.secret_hash(secret),
        "created_at": datetime(2026, 12, 1, tzinfo=UTC),
        "created_by": "admin-token",
        "rotated_from": None,
        "revoked_at": None,
        "revoked_by": None,
        "last_used_at": None,
        **changes,
    }


def test_tokens_are_prefixed_unique_and_store_only_a_digest():
    token, key_id, digest = utility_intake.new_token()
    other, other_key, _ = utility_intake.new_token()
    assert token.startswith(f"olui_{key_id}_")
    assert key_id != other_key and token != other
    parsed_key, secret = utility_intake.parse_token(token)
    assert parsed_key == key_id
    assert digest == utility_intake.secret_hash(secret)
    assert secret not in digest


@pytest.mark.parametrize(
    "token",
    [
        "",
        "olui_",
        "olui_0123456789abcdef",
        "olui_0123456789abcdef_" + "a" * 42,
        "olui_0123456789abcdef_" + "a" * 44,
        "olui_0123456789ABCDEF_" + "a" * 43,
        "olk_0123456789abcdef_" + "a" * 43,
        " olui_0123456789abcdef_" + "a" * 43,
        "olui_0123456789abcdef_" + "a" * 42 + "!",
    ],
)
def test_malformed_tokens_do_not_parse(token):
    assert utility_intake.parse_token(token) is None


def test_public_credential_never_contains_the_digest():
    token, _, _ = utility_intake.new_token()
    public = utility_intake.public_credential(_credential(token))
    assert "secret_hash" not in public
    assert public["active"] is True
    assert public["created_at"] == "2026-12-01T00:00:00+00:00"


def _post(client, token, territory="dietikon", route="e66"):
    return client.post(
        f"/api/utility/v1/territories/{territory}/{route}",
        headers={"Authorization": f"Bearer {token}"},
        data=b"<xml/>",
        content_type="application/xml",
    )


def test_valid_credential_reaches_the_shared_handler_and_is_audited(client, caplog):
    token, _, _ = utility_intake.new_token()
    credential = _credential(token)
    caplog.set_level(logging.DEBUG)
    order = Mock()
    order.receive_e66.return_value = ({"status": "accepted"}, 201)
    with (
        patch("database.get_utility_intake_credential", return_value=credential),
        patch("database.record_utility_intake", order.record),
        patch("calculated_values_intake.receive_e66", order.receive_e66),
    ):
        response = _post(client, token)
    assert response.status_code == 201
    digest = hashlib.sha256(b"<xml/>").hexdigest()
    assert order.mock_calls == [
        call.record(credential, "metering:e66", "received", None, digest),
        call.receive_e66("dietikon"),
        call.record(credential, "metering:e66", "completed", 201, digest),
    ]
    assert credential["key_id"] in caplog.text
    assert token not in caplog.text
    assert utility_intake.parse_token(token)[1] not in caplog.text


def test_unrecorded_receipt_fails_closed_before_processing(client):
    token, _, _ = utility_intake.new_token()
    with (
        patch(
            "database.get_utility_intake_credential", return_value=_credential(token)
        ),
        patch(
            "database.record_utility_intake",
            side_effect=psycopg2.OperationalError("down"),
        ),
        patch("calculated_values_intake.receive_e66") as receive,
    ):
        response = _post(client, token)
    assert response.status_code == 503
    assert response.get_json() == {"error": "calculated_values_unavailable"}
    receive.assert_not_called()


def test_failed_outcome_audit_logs_only_key_and_error_type(client, caplog):
    token, _, _ = utility_intake.new_token()
    credential = _credential(token)
    with (
        patch("database.get_utility_intake_credential", return_value=credential),
        patch(
            "database.record_utility_intake",
            side_effect=[None, psycopg2.OperationalError("synthetic-detail")],
        ),
        patch(
            "calculated_values_intake.receive_e66",
            return_value=({"status": "accepted"}, 201),
        ),
    ):
        response = _post(client, token)
    assert response.status_code == 201
    assert credential["key_id"] in caplog.text
    assert "OperationalError" in caplog.text
    assert "synthetic-detail" not in caplog.text


def test_storage_error_in_json_intake_is_sanitized(client, caplog):
    token, _, _ = utility_intake.new_token()
    with (
        patch(
            "database.get_utility_intake_credential", return_value=_credential(token)
        ),
        patch("database.record_utility_intake") as record,
        patch(
            "vnb_calculated_values.accept_delivery",
            side_effect=psycopg2.IntegrityError("Failing row contains synthetic-value"),
        ),
    ):
        response = client.post(
            "/api/utility/v1/territories/dietikon/calculated-values",
            headers={"Authorization": f"Bearer {token}"},
            json={"delivery": {"records": []}},
        )
    assert response.status_code == 503
    assert response.get_json() == {"error": "calculated_values_unavailable"}
    assert "synthetic-value" not in caplog.text
    assert record.call_args.args[2:4] == ("completed", 503)


def test_oversized_body_with_valid_credential_is_audited(client):
    client.application.config["MAX_CONTENT_LENGTH"] = 16
    token, _, _ = utility_intake.new_token()
    credential = _credential(token)
    with (
        patch("database.get_utility_intake_credential", return_value=credential),
        patch("database.record_utility_intake") as record,
        patch("calculated_values_intake.receive_e66") as receive,
    ):
        response = client.post(
            "/api/utility/v1/territories/dietikon/e66",
            headers={"Authorization": f"Bearer {token}"},
            data=b"<xml>" + b"x" * 64 + b"</xml>",
            content_type="application/xml",
        )
    assert response.status_code == 413
    receive.assert_not_called()
    record.assert_called_once_with(credential, "metering:e66", "refused", 413, None)


def test_oversized_body_without_credential_is_not_audited(client):
    client.application.config["MAX_CONTENT_LENGTH"] = 16
    with patch("database.record_utility_intake") as record:
        response = client.post(
            "/api/utility/v1/territories/dietikon/e66",
            data=b"<xml>" + b"x" * 64 + b"</xml>",
            content_type="application/xml",
        )
    assert response.status_code in {401, 413}
    record.assert_not_called()


@pytest.mark.parametrize(
    "changes,territory,route,status,error",
    [
        (
            {"revoked_at": datetime(2026, 12, 2, tzinfo=UTC)},
            "dietikon",
            "e66",
            401,
            "invalid_credential",
        ),
        ({"secret_hash": "0" * 64}, "dietikon", "e66", 401, "invalid_credential"),
        ({}, "baden", "e66", 403, "territory_denied"),
        (
            {"capabilities": ["metering:calculated_values"]},
            "dietikon",
            "e66",
            403,
            "capability_denied",
        ),
        (
            {"capabilities": ["metering:e66"]},
            "dietikon",
            "calculated-values",
            403,
            "capability_denied",
        ),
    ],
)
def test_scope_checks_run_before_the_handler(
    client, changes, territory, route, status, error
):
    token, _, _ = utility_intake.new_token()
    with (
        patch(
            "database.get_utility_intake_credential",
            return_value=_credential(token, **changes),
        ),
        patch("database.record_utility_intake") as record,
        patch("calculated_values_intake.receive_e66") as receive_e66,
        patch("calculated_values_intake.receive_json") as receive_json,
    ):
        response = _post(client, token, territory, route)
    assert response.status_code == status
    assert response.get_json() == {"error": error}
    assert response.headers["Cache-Control"] == "no-store"
    receive_e66.assert_not_called()
    receive_json.assert_not_called()
    if status == 401:
        assert "Bearer" in response.headers["WWW-Authenticate"]
        record.assert_not_called()
    else:
        assert "WWW-Authenticate" not in response.headers
        assert record.call_args.args[2:4] == ("refused", 403)


def test_unknown_key_is_unauthenticated_without_logging_the_secret(client, caplog):
    token, key_id, _ = utility_intake.new_token()
    with patch("database.get_utility_intake_credential", return_value=None):
        response = _post(client, token)
    assert response.status_code == 401
    assert key_id in caplog.text
    assert token not in caplog.text


def test_database_outage_is_reported_as_unavailable(client):
    token, _, _ = utility_intake.new_token()
    with patch(
        "database.get_utility_intake_credential",
        side_effect=psycopg2.OperationalError("down"),
    ):
        response = _post(client, token)
    assert response.status_code == 503


def test_intake_routes_are_rate_limited(client):
    token, _, _ = utility_intake.new_token()
    with (
        patch("database.get_utility_intake_credential", return_value=None),
        patch("database.record_utility_intake") as record,
    ):
        statuses = [_post(client, token).status_code for _ in range(121)]
    assert statuses[:120] == [401] * 120
    assert statuses[120] == 429
    record.assert_not_called()


def test_rate_limited_valid_credential_is_audited(client):
    token, _, _ = utility_intake.new_token()
    credential = _credential(token)
    with (
        patch("database.get_utility_intake_credential", return_value=credential),
        patch("database.record_utility_intake") as record,
        patch(
            "calculated_values_intake.receive_e66",
            return_value=({"status": "accepted"}, 201),
        ) as receive,
    ):
        statuses = [_post(client, token).status_code for _ in range(121)]
    assert statuses[120] == 429
    assert receive.call_count == 120
    assert record.call_args == call(credential, "metering:e66", "refused", 429, None)


def _disconnect():
    return patch("flask.wrappers.Request.get_data", side_effect=ClientDisconnected())


def test_body_read_failure_with_valid_credential_is_audited(client):
    token, _, _ = utility_intake.new_token()
    credential = _credential(token)
    with (
        patch("database.get_utility_intake_credential", return_value=credential),
        patch("database.record_utility_intake") as record,
        patch("calculated_values_intake.receive_e66") as receive,
        _disconnect(),
    ):
        response = _post(client, token)
    assert response.status_code == 400
    receive.assert_not_called()
    record.assert_called_once_with(credential, "metering:e66", "refused", 400, None)


def test_rate_limited_request_is_audited_before_any_body_read(client):
    token, _, _ = utility_intake.new_token()
    credential = _credential(token)
    with (
        patch("database.get_utility_intake_credential", return_value=credential),
        patch("database.record_utility_intake") as record,
        _disconnect(),
    ):
        statuses = [_post(client, token).status_code for _ in range(121)]
    assert statuses == [400] * 120 + [429]
    assert record.call_count == 121
    assert record.call_args == call(credential, "metering:e66", "refused", 429, None)


@pytest.mark.parametrize("scheme", ["Bearer", "bearer", "BEARER"])
def test_bearer_scheme_is_case_insensitive(client, scheme):
    token, _, _ = utility_intake.new_token()
    with (
        patch(
            "database.get_utility_intake_credential", return_value=_credential(token)
        ),
        patch("database.record_utility_intake"),
        patch(
            "calculated_values_intake.receive_e66",
            return_value=({"status": "accepted"}, 201),
        ),
    ):
        response = client.post(
            "/api/utility/v1/territories/dietikon/e66",
            headers={"Authorization": f"{scheme} {token}"},
            data=b"<xml/>",
            content_type="application/xml",
        )
    assert response.status_code == 201
