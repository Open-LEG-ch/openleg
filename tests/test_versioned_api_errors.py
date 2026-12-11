# SPDX-License-Identifier: AGPL-3.0-or-later
"""Versioned APIs answer every error with their documented JSON envelope."""

import json
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml
from jsonschema import Draft202012Validator
from referencing import Registry, Resource

from tests.test_app_organic_routes import full_app_module as organic_app_module

full_app_module = organic_app_module

ROOT = Path(__file__).resolve().parents[1]
PUBLIC = json.loads((ROOT / "docs/openapi/public-v1.json").read_text())
OPERATOR = yaml.safe_load((ROOT / "docs/openapi/operator-v1.yaml").read_text())


def _validate(spec, schema_name, body):
    registry = Registry().with_resource(
        "urn:spec",
        Resource.from_contents(
            {"$schema": "https://json-schema.org/draft/2020-12/schema", **spec}
        ),
    )
    Draft202012Validator(
        {"$ref": f"urn:spec#/components/schemas/{schema_name}"}, registry=registry
    ).validate(body)


@pytest.fixture
def client(full_app_module):
    app = full_app_module.web
    app.config["PROPAGATE_EXCEPTIONS"] = False
    return app.test_client()


@pytest.mark.parametrize(
    ("method", "path", "status", "code", "retryable"),
    [
        ("get", "/api/v1/no-such-route", 404, "not_found", False),
        ("delete", "/api/v1/tariffs", 405, "method_not_allowed", False),
        ("get", "/api/v1/registry/unknown-slug", 404, "not_found", False),
        ("post", "/api/v1/leg/value-gap", 400, "invalid_request", False),
    ],
)
def test_public_errors_use_the_public_envelope(
    client, method, path, status, code, retryable
):
    with patch("database.get_registry_entry_by_slug", return_value=None):
        response = getattr(client, method)(path, json={})

    assert response.status_code == status
    assert response.mimetype == "application/json"
    body = response.get_json()
    assert body["code"] == code
    assert body["retryable"] is retryable
    assert isinstance(body["error"], str)
    _validate(PUBLIC, "Error", body)
    if status == 405:
        assert "GET" in response.headers["Allow"]


def test_an_unexpected_public_failure_is_a_json_500(client):
    with patch(
        "database.get_all_elcom_tariffs", side_effect=RuntimeError("secret detail")
    ):
        response = client.get("/api/v1/tariffs")

    assert response.status_code == 500
    assert response.get_json() == {
        "error": "Internal server error",
        "code": "internal_error",
        "retryable": False,
    }
    assert "secret detail" not in response.get_data(as_text=True)


@pytest.fixture(autouse=True)
def _normal_release_mode(monkeypatch):
    """Keep a read-only release environment from answering before the routes."""
    monkeypatch.setenv("OPENLEG_RELEASE_READ_ONLY", "0")


def _contract_app():
    from app import create_app

    return create_app(
        {
            "TESTING": True,
            "SECRET_KEY": "synthetic-contract-session",
            "APP_BASE_URL": "http://localhost",
            "RATELIMIT_STORAGE_URI": "memory://",
            "RATELIMIT_ENABLED": True,
        },
        load_environment=False,
        check_database=False,
    )


def test_public_rate_limit_keeps_its_fields_and_header():
    client = _contract_app().test_client()
    for _ in range(240):
        assert client.get("/api/v1/openapi.json").status_code == 200

    response = client.get("/api/v1/openapi.json")

    body = response.get_json()
    assert response.status_code == 429
    assert int(response.headers["Retry-After"]) > 0
    assert body["retry_after_seconds"] > 0
    assert (body["code"], body["retryable"]) == ("rate_limited", True)
    _validate(PUBLIC, "RateLimitError", body)


@pytest.mark.parametrize(
    ("method", "path", "status", "code"),
    [
        ("get", "/api/operator/v1/no-such-route", 404, "not_found"),
        (
            "delete",
            "/api/operator/v1/communities/c1/formation",
            405,
            "method_not_allowed",
        ),
    ],
)
def test_operator_framework_errors_use_the_operator_envelope(
    client, method, path, status, code
):
    response = getattr(client, method)(path)

    assert response.status_code == status
    body = response.get_json()
    assert body["schema_version"] == "operator-api/1"
    assert body["code"] == code
    assert response.headers["Cache-Control"] == "no-store"
    _validate(OPERATOR, "Error", body)


def test_the_api_docs_page_stays_html(client):
    response = client.get("/api/v1/docs")

    assert response.status_code == 200
    assert response.mimetype == "text/html"


def test_browser_routes_keep_the_html_error_page(client):
    response = client.get("/no-such-page")

    assert response.status_code == 404
    assert response.mimetype == "text/html"


@pytest.mark.parametrize(
    ("path", "envelope"),
    [
        ("/api/v1/tariffs", "public"),
        ("/api/operator/v1/communities/c1/formation", "operator"),
    ],
)
def test_read_only_release_mode_answers_json_on_api_routes(path, envelope):
    from flask import Flask

    import release_mode

    app = Flask(__name__)
    release_mode.install_http_guard(app, read_only=True)
    app.add_url_rule(path, "write", lambda: "", methods=["POST"])

    response = app.test_client().post(path)

    assert response.status_code == 503
    assert response.headers["Retry-After"] == "60"
    body = response.get_json()
    assert (body["code"], body["retryable"]) == ("unavailable", True)
    _validate(PUBLIC if envelope == "public" else OPERATOR, "Error", body)


def test_every_public_operation_documents_its_error_envelope():
    for operations in PUBLIC["paths"].values():
        for operation in operations.values():
            assert operation["responses"]["default"]["content"]["application/json"][
                "schema"
            ] == {"$ref": "#/components/schemas/Error"}


@pytest.mark.parametrize("path", ["/api/v1/limited", "/api/operator/v1/limited"])
def test_a_supplied_retry_after_survives_the_rate_limit_handler(full_app_module, path):
    from werkzeug.exceptions import TooManyRequests

    app = full_app_module.web
    app.config["PROPAGATE_EXCEPTIONS"] = False

    def limited():
        raise TooManyRequests(retry_after=321)

    app.add_url_rule(path, "limited", limited)

    response = app.test_client().get(path)

    assert response.status_code == 429
    assert response.headers["Retry-After"] == "321"
    if path.startswith("/api/v1/"):
        assert response.get_json()["retry_after_seconds"] == 321


@pytest.mark.parametrize("path", ["/api/v1/limited", "/api/operator/v1/limited"])
def test_a_retry_after_date_becomes_whole_seconds(full_app_module, path):
    from datetime import UTC, datetime, timedelta

    from werkzeug.exceptions import TooManyRequests

    app = full_app_module.web
    app.config["PROPAGATE_EXCEPTIONS"] = False

    def limited():
        raise TooManyRequests(retry_after=datetime.now(UTC) + timedelta(minutes=5))

    app.add_url_rule(path, "limited", limited)

    response = app.test_client().get(path)

    assert response.status_code == 429
    seconds = int(response.headers["Retry-After"])
    assert 290 <= seconds <= 300
    if path.startswith("/api/v1/"):
        assert response.get_json()["retry_after_seconds"] == seconds


@pytest.mark.parametrize("path", ["/api/v1/limited", "/api/operator/v1/limited"])
@pytest.mark.parametrize(
    ("supplied", "expected"),
    [
        ("Thu, 01 Jan 1970 00:00:00 GMT", 1),
        ("0", 1),
        ("\u00b2 ", 60),
        ("soon", 60),
        ("9" * 4301, 60),
        ("Thu, 01 Jan 999999999999999999999999 00:00:00 GMT", 60),
    ],
)
def test_an_unusable_retry_after_still_gives_a_positive_whole_number(
    full_app_module, path, supplied, expected
):
    from werkzeug.exceptions import TooManyRequests

    app = full_app_module.web
    app.config["PROPAGATE_EXCEPTIONS"] = False

    def limited():
        error = TooManyRequests()
        error.retry_after = None
        response = error.get_response()
        response.headers["Retry-After"] = supplied
        raise TooManyRequests(response=response)

    app.add_url_rule(path, "limited", limited)

    response = app.test_client().get(path)

    assert response.status_code == 429
    assert response.headers["Retry-After"] == str(expected)
    if path.startswith("/api/v1/"):
        assert response.get_json()["retry_after_seconds"] == expected


@pytest.mark.parametrize("path", ["/api/v1/challenge", "/api/operator/v1/challenge"])
def test_a_framework_401_keeps_every_challenge(full_app_module, path):
    from werkzeug.datastructures import WWWAuthenticate
    from werkzeug.exceptions import Unauthorized

    app = full_app_module.web
    app.config["PROPAGATE_EXCEPTIONS"] = False

    def challenge():
        raise Unauthorized(
            www_authenticate=[
                WWWAuthenticate("basic", {"realm": "openleg"}),
                WWWAuthenticate("bearer"),
            ]
        )

    app.add_url_rule(path, "challenge", challenge)

    response = app.test_client().get(path)

    assert response.status_code == 401
    challenges = response.headers.getlist("WWW-Authenticate")
    assert len(challenges) == 2
    assert challenges[0].lower().startswith("basic")
    assert challenges[1].lower().startswith("bearer")


@pytest.mark.parametrize(
    ("path", "envelope"), [("/api/v1", "public"), ("/api/operator/v1", "operator")]
)
def test_the_namespace_roots_answer_json(client, path, envelope):
    response = client.get(path)

    assert response.status_code == 404
    assert response.mimetype == "application/json"
    _validate(
        PUBLIC if envelope == "public" else OPERATOR, "Error", response.get_json()
    )


@pytest.mark.parametrize("path", ["/api/v1x", "/api/operator/v1x/a", "/api/v1docs"])
def test_lookalike_paths_keep_the_html_error_page(client, path):
    response = client.get(path)

    assert response.status_code == 404
    assert response.mimetype == "text/html"


@pytest.mark.parametrize("status", [400, 401, 403, 404, 405, 409, 413, 429, 500, 503])
def test_every_public_error_code_is_in_the_public_contract(status):
    import api_errors

    _validate(
        PUBLIC,
        "Error",
        {
            "error": "x",
            "code": api_errors.error_code(status).value,
            "retryable": api_errors.retryable(status),
        },
    )


def test_a_framework_401_on_a_public_route_matches_the_contract(full_app_module):
    from werkzeug.exceptions import Unauthorized

    app = full_app_module.web
    app.config["PROPAGATE_EXCEPTIONS"] = False

    def denied():
        raise Unauthorized()

    app.add_url_rule("/api/v1/denied", "denied", denied)

    response = app.test_client().get("/api/v1/denied")

    assert response.status_code == 401
    _validate(PUBLIC, "Error", response.get_json())


def test_every_operator_operation_documents_failure_and_maintenance():
    from tests.operator_contract_helpers import resolve

    for item in OPERATOR["paths"].values():
        for operation in item.values():
            responses = operation["responses"]
            assert resolve(OPERATOR, responses["500"])["content"]
            maintenance = resolve(OPERATOR, responses["503"])
            assert "Retry-After" in maintenance["headers"]


def test_a_read_only_operator_read_matches_the_contract():
    import release_mode
    from tests.operator_contract_helpers import validate_response

    app = _contract_app()
    release_mode.install_http_guard(app, read_only=True)
    app.before_request_funcs[None].insert(0, app.before_request_funcs[None].pop())
    path = "/api/operator/v1/communities/{community_id}/formation"

    response = app.test_client().get(path.format(community_id="c1"))

    assert response.status_code == 503
    assert response.headers["Retry-After"] == "60"
    validate_response(OPERATOR, path, "get", response)
