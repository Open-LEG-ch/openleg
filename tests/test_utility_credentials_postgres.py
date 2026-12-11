# SPDX-License-Identifier: AGPL-3.0-or-later
"""Utility intake credential lifecycle through authenticated HTTP and PostgreSQL."""

import re

import pytest

import database as db
import utility_intake
from tests import test_store_billing_postgres
from tests.test_i18n import _synthetic_environment

billing_database = test_store_billing_postgres.billing_database
pytestmark = pytest.mark.integration

ADMIN = {"X-Admin-Token": "synthetic-admin"}


def _issue(client_id, territory="dietikon", capabilities=None):
    _, key_id, digest = utility_intake.new_token()
    return db.create_utility_intake_credential(
        client_id,
        territory,
        list(db.UTILITY_INTAKE_CAPABILITIES) if capabilities is None else capabilities,
        key_id=key_id,
        secret_hash=digest,
        created_by="test",
    )


@pytest.fixture
def portal(billing_database, monkeypatch):
    for territory in ("dietikon", "baden"):
        assert db.upsert_tenant(territory, {})
    keys = {}
    for identity in ("owner", "other"):
        assert db.save_utility_client(
            identity,
            identity + " grid",
            identity + "@example.org",
        )
        keys[identity] = _issue(identity)["key_id"]
    with _synthetic_environment():
        from app import create_app

        app = create_app(
            {"TESTING": True, "RATELIMIT_STORAGE_URI": "memory://"},
            load_environment=False,
            check_database=False,
        )
    monkeypatch.setenv("ADMIN_TOKEN", "synthetic-admin")
    app.intake_keys = keys
    return app


def _client(portal, identity="owner"):
    client = portal.test_client()
    with client.session_transaction() as session:
        session["utility_client_id"] = identity
    return client


def _csrf(client):
    page = client.get("/utility/dashboard")
    assert page.status_code == 200
    return re.search(r'name="csrf_token" value="([^"]+)"', page.text)[1]


def _credentials():
    return {row["key_id"]: row for row in db.list_utility_intake_credentials()}


def _paths(portal, identity="owner"):
    key = portal.intake_keys[identity]
    return (
        f"/utility/intake-credentials/{key}/rotate",
        f"/utility/intake-credentials/{key}/revoke",
    )


def test_dashboard_lists_only_own_credentials_and_bearer_usage(portal):
    page = _client(portal).get("/utility/dashboard")
    assert page.status_code == 200
    assert portal.intake_keys["owner"] in page.text
    assert portal.intake_keys["other"] not in page.text
    assert "Authorization: Bearer &lt;token&gt;" in page.text
    assert "/api/utility/v1/territories/dietikon/e66" in page.text
    assert "/api/utility/v1/territories/dietikon/calculated-values" in page.text
    assert "X-API-Key" not in page.text
    assert "/utility/api-key" not in page.text


def test_dashboard_without_credentials_offers_no_controls(portal):
    assert db.save_utility_client("fresh", "fresh grid", "fresh@example.org")
    page = _client(portal, "fresh").get("/utility/dashboard")
    assert "Noch kein Zugang für Messdaten vorhanden." in page.text
    assert "rotate-intake-btn bg-brand" not in page.text


def test_old_single_key_routes_are_gone(portal):
    client = _client(portal)
    token = _csrf(client)
    for path in ("/utility/api-key", "/utility/api-key/revoke"):
        assert client.post(path, data={"csrf_token": token}).status_code == 404


def test_rotation_replaces_the_secret_once_without_widening_scope(portal, caplog):
    client = _client(portal)
    token = _csrf(client)
    old_key = portal.intake_keys["owner"]
    before = _credentials()
    response = client.post(
        f"/utility/intake-credentials/{old_key}/rotate",
        headers={"X-CSRF-Token": token},
        json={"territory": "baden", "capabilities": ["metering:e66"]},
    )
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    raw = response.json["token"]
    new = response.json["credential"]
    assert raw.startswith(f"olui_{new['key_id']}_")
    assert "secret_hash" not in new
    after = _credentials()
    assert after[old_key]["revoked_at"] is not None
    assert after[old_key]["revoked_by"] == "utility:owner"
    stored = after[new["key_id"]]
    assert stored["rotated_from"] == before[old_key]["id"]
    assert stored["territory"] == "dietikon"
    assert sorted(stored["capabilities"]) == sorted(db.UTILITY_INTAKE_CAPABILITIES)
    full = db.get_utility_intake_credential(new["key_id"])
    assert full["secret_hash"] == utility_intake.secret_hash(raw.split("_", 2)[2])
    assert raw not in client.get("/utility/dashboard").text
    assert raw not in caplog.text
    assert raw.split("_", 2)[2] not in caplog.text
    other = portal.intake_keys["other"]
    assert after[other] == before[other]
    # A rotated-away credential cannot be rotated again.
    again = client.post(
        f"/utility/intake-credentials/{old_key}/rotate",
        headers={"X-CSRF-Token": token},
    )
    assert again.status_code == 404
    assert len(_credentials()) == len(after)


def test_portal_cannot_rotate_or_revoke_another_clients_credential(portal):
    client = _client(portal)
    token = _csrf(client)
    before = _credentials()
    for path in _paths(portal, "other"):
        response = client.post(
            path, headers={"X-CSRF-Token": token}, data={"csrf_token": token}
        )
        assert response.status_code == 404
    assert _credentials() == before


def test_revocation_is_scoped_and_repeatable(portal):
    client = _client(portal)
    token = _csrf(client)
    _, revoke = _paths(portal)
    before = _credentials()
    response = client.post(revoke, data={"csrf_token": token})
    assert response.status_code == 302
    assert response.location.endswith("/utility/dashboard")
    after = _credentials()
    owner, other = portal.intake_keys["owner"], portal.intake_keys["other"]
    assert after[owner]["revoked_at"] is not None
    assert after[owner]["revoked_by"] == "utility:owner"
    assert after[other] == before[other]
    assert client.post(revoke, data={"csrf_token": token}).status_code == 302
    assert _credentials()[owner]["revoked_at"] == after[owner]["revoked_at"]


@pytest.mark.parametrize("operation", [0, 1])
@pytest.mark.parametrize("supplied", [None, "wrong", "é"])
def test_credential_writes_reject_missing_wrong_and_non_ascii_csrf(
    portal, operation, supplied
):
    client = _client(portal)
    _csrf(client)
    before = _credentials()
    data = {} if supplied is None else {"csrf_token": supplied}
    assert client.post(_paths(portal)[operation], data=data).status_code == 403
    assert _credentials() == before


def test_tokens_from_another_session_do_not_authorize_credential_changes(portal):
    first, second = _client(portal), _client(portal, "other")
    first_token, second_token = _csrf(first), _csrf(second)
    assert first_token != second_token
    before = _credentials()
    for path in _paths(portal, "other"):
        assert second.post(path, data={"csrf_token": first_token}).status_code == 403
    assert _credentials() == before


@pytest.mark.parametrize("operation", [0, 1])
def test_anonymous_and_missing_clients_cannot_change_credentials(portal, operation):
    before = _credentials()
    for client in (portal.test_client(), _client(portal, "nonexistent")):
        response = client.post(
            _paths(portal)[operation], data={"csrf_token": "anything"}
        )
        assert response.status_code == 302
        assert response.location.endswith("/utility/login")
    assert _credentials() == before


@pytest.mark.parametrize("operation", [0, 1])
def test_failed_database_writes_do_not_report_success(portal, operation):
    client = _client(portal)
    token = _csrf(client)
    before = _credentials()
    with db.get_connection() as conn, conn.cursor() as cur:
        cur.execute("""CREATE FUNCTION reject_credential_write() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN RAISE EXCEPTION 'synthetic credential write failure'; END $$""")
        cur.execute("""CREATE TRIGGER reject_credential_write BEFORE UPDATE ON utility_intake_credentials
            FOR EACH ROW WHEN (OLD.client_id='owner') EXECUTE FUNCTION reject_credential_write()""")
    response = client.post(_paths(portal)[operation], data={"csrf_token": token})
    assert response.status_code == 503
    if response.is_json:
        assert response.json["error"] == "Der Zugang konnte nicht geändert werden."
        assert "token" not in response.json
    else:
        assert "Der Zugang konnte nicht geändert werden." in response.text
    assert _credentials() == before


@pytest.mark.parametrize("operation", [0, 1])
def test_stale_account_token_cannot_modify_the_next_signed_in_client(portal, operation):
    client = _client(portal)
    old_token = _csrf(client)
    assert (
        client.post("/utility/logout", data={"csrf_token": old_token}).status_code
        == 302
    )
    assert db.set_utility_magic_token(
        "other", "fictional-other-login-token-000001", 900
    )
    login = client.get("/utility/access/fictional-other-login-token-000001")
    assert login.status_code == 302
    before = _credentials()
    path = _paths(portal, "other")[operation]
    # Do not load the new dashboard first: the old tab must already be denied.
    assert client.post(path, data={"csrf_token": old_token}).status_code == 403
    assert _credentials() == before
    token = _csrf(client)
    assert token != old_token
    response = client.post(path, data={"csrf_token": token})
    assert response.status_code == (200 if operation == 0 else 302)
    after = _credentials()
    owner = portal.intake_keys["owner"]
    assert after[owner] == before[owner]
    assert after[portal.intake_keys["other"]]["revoked_at"] is not None


def test_admin_issues_lists_and_revokes_scoped_credentials(portal, caplog):
    client = portal.test_client()
    response = client.post(
        "/admin/utility-intake-credentials",
        headers=ADMIN,
        json={
            "client_id": "owner",
            "territory": "baden",
            "capabilities": ["metering:e66"],
        },
    )
    assert response.status_code == 201
    assert response.headers["Cache-Control"] == "no-store"
    raw = response.json["token"]
    credential = response.json["credential"]
    assert credential["territory"] == "baden"
    assert credential["capabilities"] == ["metering:e66"]
    assert credential["created_by"] == "admin-token"
    assert "secret_hash" not in credential
    assert raw not in caplog.text
    listing = client.get(
        "/admin/utility-intake-credentials?client_id=owner", headers=ADMIN
    )
    assert listing.status_code == 200
    keys = [item["key_id"] for item in listing.json["credentials"]]
    assert set(keys) == {credential["key_id"], portal.intake_keys["owner"]}
    assert raw not in listing.text
    assert "secret_hash" not in listing.text
    revoked = client.post(
        f"/admin/utility-intake-credentials/{credential['key_id']}/revoke",
        headers=ADMIN,
    )
    assert revoked.status_code == 200
    assert revoked.json["credential"]["active"] is False
    assert _credentials()[credential["key_id"]]["revoked_by"] == "admin-token"
    missing = client.post(
        "/admin/utility-intake-credentials/0000000000000000/revoke", headers=ADMIN
    )
    assert missing.status_code == 404


@pytest.mark.parametrize(
    "body,status,error",
    [
        ([], 400, "invalid_payload"),
        ({"territory": "dietikon", "capabilities": ["metering:e66"]}, 400, None),
        ({"client_id": "owner", "territory": "Bad Territory"}, 400, None),
        (
            {"client_id": "owner", "territory": "dietikon", "capabilities": []},
            400,
            None,
        ),
        (
            {"client_id": "owner", "territory": "dietikon", "capabilities": ["admin"]},
            400,
            "invalid_capabilities",
        ),
        (
            {
                "client_id": "owner",
                "territory": "dietikon",
                "capabilities": "metering:e66",
            },
            400,
            "invalid_capabilities",
        ),
        (
            {
                "client_id": "missing",
                "territory": "dietikon",
                "capabilities": ["metering:e66"],
            },
            404,
            "unknown_client_or_territory",
        ),
        (
            {
                "client_id": "owner",
                "territory": "nowhere",
                "capabilities": ["metering:e66"],
            },
            404,
            "unknown_client_or_territory",
        ),
    ],
)
def test_admin_rejects_invalid_scopes_without_storing(portal, body, status, error):
    before = _credentials()
    response = portal.test_client().post(
        "/admin/utility-intake-credentials", headers=ADMIN, json=body
    )
    assert response.status_code == status
    assert "token" not in response.json
    if error:
        assert response.json["error"] == error
    assert _credentials() == before


@pytest.mark.parametrize(
    "method,path",
    [
        ("get", "/admin/utility-intake-credentials"),
        ("post", "/admin/utility-intake-credentials"),
        ("post", "/admin/utility-intake-credentials/{key}/revoke"),
    ],
)
def test_credential_administration_needs_the_admin_token(portal, method, path):
    before = _credentials()
    target = path.format(key=portal.intake_keys["owner"])
    body = {
        "client_id": "owner",
        "territory": "baden",
        "capabilities": ["metering:e66"],
    }
    for client, headers in (
        (portal.test_client(), {}),
        (portal.test_client(), {"X-Admin-Token": "wrong"}),
        (_client(portal), {}),
    ):
        response = getattr(client, method)(target, headers=headers, json=body)
        assert response.status_code == 403
    assert _credentials() == before


def test_rotation_response_lets_the_page_manage_the_replacement(portal):
    client = _client(portal)
    token = _csrf(client)
    page = client.get("/utility/dashboard").text
    response = client.post(
        f"/utility/intake-credentials/{portal.intake_keys['owner']}/rotate",
        headers={"X-CSRF-Token": token},
    )
    new = response.json["credential"]
    assert new["active"] is True
    # The page script renders the replacement from these fields without a reload.
    assert response.json["rotate_url"] == (
        f"/utility/intake-credentials/{new['key_id']}/rotate"
    )
    assert response.json["revoke_url"] == (
        f"/utility/intake-credentials/{new['key_id']}/revoke"
    )
    for field in ("data.credential", "data.rotate_url", "data.revoke_url"):
        assert field in page
    revoked = client.post(response.json["revoke_url"], data={"csrf_token": token})
    assert revoked.status_code in (200, 302, 303)
    assert _credentials()[new["key_id"]]["revoked_at"] is not None
