# SPDX-License-Identifier: AGPL-3.0-or-later
"""Public data routes tell a failed database read apart from empty data."""

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import psycopg2
import pytest

from tests.test_app_organic_routes import full_app_module as organic_app_module

full_app_module = organic_app_module


@pytest.fixture(autouse=True)
def _normal_release_mode(monkeypatch):
    """Run before the app reload so a read-only release cannot answer first."""
    monkeypatch.setenv("OPENLEG_RELEASE_READ_ONLY", "0")


ROOT = Path(__file__).resolve().parents[1]

LISTS = [
    ("/api/v1/registry", "entries"),
    ("/api/v1/municipalities", "municipalities"),
    ("/api/v1/municipalities/261/tariffs", "tariffs"),
    ("/api/v1/tariffs", "tariffs"),
    ("/api/v1/rankings", "rankings"),
    ("/api/v1/search?q=Zu", "results"),
    ("/api/v1/site/rankings", "rankings"),
    ("/api/v1/site/rankings/movers", "movers"),
]
DETAILS = [
    ("GET", "/api/v1/registry/leg-example"),
    ("GET", "/api/v1/municipalities/261"),
    ("GET", "/api/v1/municipalities/261/solar"),
    ("GET", "/api/v1/municipalities/261/score"),
    ("GET", "/api/v1/municipalities/261/leg-potential"),
    ("POST", "/api/v1/leg/value-gap"),
]
ROUTES = [("GET", path) for path, _ in LISTS] + DETAILS


def _request(client, method, path):
    if method == "POST":
        return client.post(path, json={"bfs_number": 261})
    return client.get(path)


def _database_returning_no_rows():
    cursor = MagicMock()
    cursor.fetchall.return_value = []
    cursor.fetchone.return_value = None
    connection = MagicMock()
    connection.cursor.return_value.__enter__.return_value = cursor
    seam = MagicMock()
    seam.return_value.__enter__.return_value = connection
    return seam


@pytest.mark.parametrize(("method", "path"), ROUTES)
def test_a_failed_database_read_is_unavailable(full_app_module, method, path):
    client = full_app_module.web.test_client()
    failure = psycopg2.OperationalError("connection refused by 10.0.0.5")
    with patch("database.get_connection", side_effect=failure):
        response = _request(client, method, path)

    assert response.status_code == 503
    assert response.get_json() == {
        "error": "Data temporarily unavailable",
        "code": "unavailable",
        "retryable": True,
    }
    assert "10.0.0.5" not in response.get_data(as_text=True)


@pytest.mark.parametrize(("path", "collection"), LISTS)
def test_an_empty_table_is_an_empty_list(full_app_module, path, collection):
    client = full_app_module.web.test_client()
    with patch("database.get_connection", _database_returning_no_rows()):
        response = client.get(path)

    assert response.status_code == 200
    assert response.get_json()[collection] == []


@pytest.mark.parametrize(("method", "path"), DETAILS)
def test_a_missing_record_is_not_found(full_app_module, method, path):
    client = full_app_module.web.test_client()
    with patch("database.get_connection", _database_returning_no_rows()):
        response = _request(client, method, path)

    assert response.status_code == 404


@pytest.mark.parametrize(("method", "path"), ROUTES)
def test_the_contract_documents_the_unavailable_response(method, path):
    spec = json.loads((ROOT / "docs/openapi/public-v1.json").read_text())
    template = (
        path.split("?")[0]
        .removeprefix("/api/v1")
        .replace("/261", "/{bfs}")
        .replace("/leg-example", "/{slug}")
    )
    response = spec["paths"][template][method.lower()]["responses"]["503"]

    assert response["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/Error"
    }


READERS = [
    ("store.profile", "get_elcom_tariffs", (261,), {}, []),
    ("store.profile", "get_all_elcom_tariffs", (), {"year": 2026}, []),
    ("store.profile", "get_all_municipality_profiles", (), {}, []),
    ("store.profile", "get_municipality_profile", (261,), {}, None),
    ("store.profile", "get_sonnendach_municipal", (261,), {}, None),
    ("store.registry", "get_registry_entry_by_slug", ("leg-example",), {}, None),
    ("store.registry", "list_registry_entries", (), {}, []),
    ("store.ranking", "get_pv_profiles", (), {}, []),
    ("store.ranking", "get_pv_movers", (), {}, []),
]


@pytest.mark.parametrize(("module", "name", "args", "kwargs", "fallback"), READERS)
def test_only_strict_readers_raise_on_a_failed_read(
    module, name, args, kwargs, fallback
):
    import importlib

    from store.unavailable import PublicDataUnavailable

    reader = getattr(importlib.import_module(module), name)
    failure = psycopg2.OperationalError("connection refused")
    with patch("database.get_connection", side_effect=failure):
        assert reader(*args, **kwargs) == fallback
        with pytest.raises(PublicDataUnavailable):
            reader(*args, **kwargs, strict=True)
