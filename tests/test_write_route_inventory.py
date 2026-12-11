# SPDX-License-Identifier: AGPL-3.0-or-later
"""Track the security policy of every Flask rule that accepts a write method.

The inventory lists full method sets, including Flask's automatic methods.
Use session_csrf for session-backed form checks and token for explicit
credentials. Public entries include anonymous routes and read-only POSTs
without a write policy. See each reason for mixed cases and delegated checks.

Existing CSRF behavior coverage

* test_dashboard_access_routes.py (dashboard logout and LEG invitation)
* test_billing_approval.py (dashboard approval)
* test_admin_browser_session.py (admin moderation)
* test_equipment.py (form edit) and test_advisories.py (owner action)
* test_telemetry.py (management rejection and rotation)
* test_utility_credentials_postgres.py (intake credential writes) and
  test_utility_settings_postgres.py (settings)
* test_municipality_access_routes.py (logout)
* test_verein_renewal.py (member resignation), test_verein_membership.py
  (board decisions), test_verein_events.py (editor),
  test_verein_finance.py (publication) and test_verein_payments.py (recipient approval)
* test_operator_credential_guards.py (credential writes)
* test_sandbox_personas.py (persona switch), test_sandbox_billing.py (prepare),
  test_sandbox_metering.py (import), test_sandbox_formation.py (signatures),
  test_sandbox_operator.py (dispatch), test_sandbox_payments.py (confirm),
  test_sandbox_questions.py (response) and test_sandbox_telemetry.py (publish)
* test_sandbox_archive.py (archive prepare: worker CSRF reached through the
  gateway, which checks workspace ownership)
"""

import csv
import runpy
from collections import Counter
from pathlib import Path
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

import pytest

from tests.test_i18n import _synthetic_environment

ROOT = Path(__file__).resolve().parents[1]
INVENTORY = ROOT / "tests" / "fixtures" / "write_route_inventory.tsv"
FACTORIES = ("default", "oauth", "worker", "gateway")
WRITE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
POLICIES = {"session_csrf", "token", "public"}


@pytest.fixture(autouse=True)
def isolated_environment():
    with _synthetic_environment():
        yield


@pytest.fixture
def product_app():
    from app import create_app

    def build(*, oauth=False):
        config = {
            "TESTING": True,
            "APP_BASE_URL": "http://localhost",
            "RATELIMIT_STORAGE_URI": "memory://",
        }
        if oauth:
            config.update(
                OAUTH_ISSUER="https://auth.example.test",
                OAUTH_RESOURCE="https://resource.example.test",
                OAUTH_INTROSPECTION_SECRET="s" * 64,
                OAUTH_DOWNSTREAM_KEY="0123456789abcdef" * 4,  # gitleaks:allow
                OAUTH_CLIENTS={
                    "test-client": {
                        "name": "Inventory test client",
                        "redirect_uris": ["https://client.example.test/callback"],
                    }
                },
            )
        return create_app(config, load_environment=False, check_database=False)

    return build


@pytest.fixture
def worker_app(tmp_path, monkeypatch):
    import database
    import sandbox_network
    import sandbox_seed
    from sandbox_metering_fixtures import SENDER_EIC, TERRITORY

    # The WSGI module starts the worker on import. Execute it once in a scratch
    # directory without installing the process-wide network filter in pytest.
    with monkeypatch.context() as startup:
        startup.chdir(tmp_path)
        startup.setenv("OPENLEG_SANDBOX_WORKER", "1")
        startup.setenv("OPENLEG_SANDBOX_DIRECTORY", str(tmp_path))
        startup.setenv("OPENLEG_SANDBOX_WORKSPACE", "inventory")
        startup.setenv("OPENLEG_SANDBOX_MAX_UPLOAD_BYTES", "2097152")
        startup.setattr(sandbox_network, "deny_internet", Mock())
        startup.setattr(database, "init_db", Mock(return_value=True))
        startup.setattr(
            database,
            "list_sdat_sender_eics",
            Mock(return_value=[{"territory": TERRITORY, "sender_eics": [SENDER_EIC]}]),
        )
        startup.setattr(database, "is_db_available", Mock(return_value=True))
        startup.setattr(sandbox_seed, "seed_village", Mock(return_value={}))
        return runpy.run_path(str(ROOT / "sandbox_worker.py"))["application"]


@pytest.fixture
def gateway_app(tmp_path, monkeypatch):
    import sandbox_runtime

    # The gateway uses this manager to provision PostgreSQL and worker processes.
    villages = Mock(
        max_upload_bytes=2097152, lifetime_seconds=3600, inactivity_seconds=900
    )
    villages.get.return_value = None
    monkeypatch.setattr(sandbox_runtime, "Villages", Mock(return_value=villages))
    return sandbox_runtime.create_gateway(tmp_path, site_release_enabled=False)


@pytest.fixture(params=FACTORIES)
def route_map(request):
    factory = request.param
    if factory == "gateway":
        web = request.getfixturevalue("gateway_app")
    elif factory == "worker":
        web = request.getfixturevalue("worker_app")
    else:
        web = request.getfixturevalue("product_app")(oauth=factory == "oauth")
    return factory, web.url_map


def test_every_write_rule_has_a_reviewed_policy(route_map):
    factory, url_map = route_map
    actual = Counter(
        (rule.endpoint, rule.rule, " ".join(sorted(rule.methods)))
        for rule in url_map.iter_rules()
        if rule.methods & WRITE_METHODS
    )
    expected = Counter()
    with INVENTORY.open(encoding="utf-8", newline="") as inventory_file:
        for row in csv.DictReader(inventory_file, delimiter="\t"):
            assert row["policy"] in POLICIES and row["reason"].strip(), row
            factories = row["factories"].split(",")
            assert set(factories) <= set(FACTORIES), row
            assert len(factories) == len(set(factories)), row
            if factory in factories:
                expected[row["endpoint"], row["rule"], row["methods"]] += 1

    problems = []
    for key in sorted(actual.keys() | expected.keys()):
        if actual[key] > expected[key]:
            problems.append(f"Unclassified rule: {key}")
        if expected[key] > actual[key]:
            problems.append(f"Stale inventory entry: {key}")
        if expected[key] > 1:
            problems.append(f"Duplicate inventory entry: {key}")
    assert not problems, "\n".join([f"{factory} write route inventory:", *problems])


def test_oauth_consent_requires_session_csrf(product_app, monkeypatch):
    import cache
    import database

    cached_tenant = Mock()
    cached_tenant.get.return_value = b'{"territory":"zurich"}'
    monkeypatch.setattr(cache, "_redis_client", cached_tenant)
    community = {
        "community_id": "test-leg",
        "name": "Test LEG",
        "status": "active",
        "distribution_model": "proportional",
        "admin_building_id": "test-admin",
        "created_at": None,
        "formation_started_at": None,
        "dso_submitted_at": None,
        "members": [
            {"building_id": "test-admin", "status": "confirmed", "role": "admin"}
        ],
    }
    monkeypatch.setattr(
        database, "fetch_user_communities", Mock(return_value=[community])
    )
    monkeypatch.setattr(
        database, "fetch_community_with_members", Mock(return_value=community)
    )
    client = product_app(oauth=True).test_client()
    with client.session_transaction() as state:
        state["dashboard_building_id"] = "test-admin"
        state["dashboard_csrf_token"] = "csrf-secret"

    consent = {
        "client_id": "test-client",
        "redirect_uri": "https://client.example.test/callback",
        "resource": "https://resource.example.test",
        "response_type": "code",
        "scope": "community:test-leg billing.read",
        "code_challenge_method": "S256",
        "code_challenge": "a" * 43,
        "decision": "approve",
    }
    rejected = client.post("/oauth/authorize", data=consent)
    accepted = client.post(
        "/oauth/authorize", data={**consent, "csrf_token": "csrf-secret"}
    )

    # OAuth returns errors through the registered redirect. An empty selection
    # reaches capability validation only after CSRF succeeds.
    assert rejected.status_code == accepted.status_code == 302
    assert parse_qs(urlsplit(rejected.location).query)["error"] == ["access_denied"]
    assert parse_qs(urlsplit(accepted.location).query)["error"] == ["invalid_scope"]


def test_gateway_discard_requires_workspace_csrf(gateway_app):
    workspace_id = "a" * 32
    villages = gateway_app.extensions["villages"]
    villages.get.side_effect = {workspace_id: {"id": workspace_id}}.get
    villages.discard.return_value = True
    client = gateway_app.test_client()
    with client.session_transaction() as state:
        state["csrf"] = "csrf-secret"
        state["workspace"] = workspace_id

    path = f"/v/{workspace_id}/sandbox/discard"
    assert client.post(path, data={"confirm": "discard"}).status_code == 400
    villages.discard.assert_not_called()
    accepted = client.post(
        path, data={"confirm": "discard", "csrf_token": "csrf-secret"}
    )
    assert accepted.status_code == 303
    villages.discard.assert_called_once_with(workspace_id)
