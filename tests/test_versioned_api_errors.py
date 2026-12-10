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


def test_public_rate_limit_keeps_its_fields_and_header(full_app_module):
    from app import handle_rate_limit

    with full_app_module.web.test_request_context("/api/v1/tariffs"):
        response = full_app_module.web.make_response(handle_rate_limit(None))
        response = full_app_module.web.process_response(response)

    body = response.get_json()
    assert response.status_code == 429
    assert response.headers["Retry-After"]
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
