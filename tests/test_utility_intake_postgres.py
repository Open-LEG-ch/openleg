# SPDX-License-Identifier: AGPL-3.0-or-later
"""Scoped Netzbetreiber intake through HTTP, the real ingest path and PostgreSQL."""

import hashlib
import json
import logging
import xml.etree.ElementTree as ET

import pytest
from psycopg2 import errors

import utility_intake
from tests import test_calculated_values_lifecycle_postgres as lifecycle
from tests import test_e66_evidence_postgres as e66_tests

interest_database = lifecycle.interest_database
calculated_client = lifecycle.calculated_client
assignment_request = e66_tests.assignment_request
configured_e66 = e66_tests.configured_e66
pytestmark = pytest.mark.integration

E66 = "/api/utility/v1/territories/{territory}/e66"
JSON = "/api/utility/v1/territories/{territory}/calculated-values"


def _issue(db, *, territory="dietikon", capabilities=None, client_id="grid"):
    token, key_id, digest = utility_intake.new_token()
    row = db.create_utility_intake_credential(
        client_id,
        territory,
        list(db.UTILITY_INTAKE_CAPABILITIES) if capabilities is None else capabilities,
        key_id=key_id,
        secret_hash=digest,
        created_by="test",
    )
    return token, row


@pytest.fixture
def scoped(configured_e66):
    client, db, payload, source = configured_e66
    assert db.upsert_tenant("baden", {})
    assert db.save_utility_client("grid", "Synthetic grid", "grid@example.org")
    token, credential = _issue(db)
    return client, db, payload, source, token, credential


def _bearer(token):
    return {"Authorization": f"Bearer {token}"}


def _post_e66(client, source, token, territory="dietikon"):
    return client.post(
        E66.format(territory=territory),
        headers=_bearer(token),
        data=source,
        content_type="application/xml",
    )


def _post_json(client, payload, token, territory="dietikon"):
    return client.post(
        JSON.format(territory=territory),
        headers=_bearer(token),
        json={"delivery": payload, "transport": "file"},
    )


def _events(db, credential):
    return db.list_utility_intake_events(credential["id"])


def _nothing_stored(db):
    assert db.list_calculated_values_deliveries("dietikon") == []
    assert db.list_calculated_values_deliveries("baden") == []
    assert db.get_metering_point_reading_stats()["total_readings"] == 0


def test_scoped_client_submits_e66_in_its_territory(scoped, caplog):
    client, db, _, source, token, credential = scoped
    caplog.set_level(logging.DEBUG)

    response = _post_e66(client, source, token)

    assert response.status_code == 201
    result = response.get_json()
    assert result["status"] == "accepted"
    assert result["evidence_sha256"] == hashlib.sha256(source).hexdigest()
    assert response.headers["Cache-Control"] == "no-store"
    assert "Set-Cookie" not in response.headers
    assert db.get_metering_point_reading_stats()["total_readings"] == 1
    completed, received = _events(db, credential)
    for event in (completed, received):
        assert event["key_id"] == credential["key_id"]
        assert event["client_id"] == "grid"
        assert event["territory"] == "dietikon"
        assert event["capability"] == "metering:e66"
        assert event["evidence_sha256"] == hashlib.sha256(source).hexdigest()
        assert event["recorded_at"] is not None
    assert (received["event"], received["outcome_status"]) == ("received", None)
    assert (completed["event"], completed["outcome_status"]) == ("completed", 201)
    stored = db.get_utility_intake_credential(credential["key_id"])
    assert stored["last_used_at"] is not None
    secret = token.split("_", 2)[2]
    assert credential["key_id"] in caplog.text
    assert token not in caplog.text
    assert secret not in caplog.text
    assert stored["secret_hash"] not in caplog.text
    assert "SYNTHETIC-METER-1" not in caplog.text
    replay = _post_e66(client, source, token)
    assert replay.status_code == 200
    assert replay.get_json()["replayed"] is True


def test_scoped_client_submits_calculated_values_json(scoped, caplog):
    client, db, payload, _, token, credential = scoped
    caplog.set_level(logging.DEBUG)

    response = _post_json(client, payload, token)

    assert response.status_code == 201
    assert response.get_json()["status"] == "accepted"
    [delivery] = db.list_calculated_values_deliveries("dietikon")
    assert delivery["status"] == "accepted"
    assert [
        (event["event"], event["capability"], event["outcome_status"])
        for event in _events(db, credential)
    ] == [
        ("completed", "metering:calculated_values", 201),
        ("received", "metering:calculated_values", None),
    ]
    assert token not in caplog.text
    assert token.split("_", 2)[2] not in caplog.text


def test_payload_territory_cannot_override_the_path(scoped):
    client, db, payload, _, token, _ = scoped
    response = _post_json(client, {**payload, "territory": "baden"}, token)
    assert response.status_code == 201
    assert len(db.list_calculated_values_deliveries("dietikon")) == 1
    assert db.list_calculated_values_deliveries("baden") == []


def _community_traces(db, community_id):
    with db.get_connection() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT count(*) AS n FROM vnb_calculated_values_deliveries WHERE community_id = %s",
            (community_id,),
        )
        deliveries = cur.fetchone()["n"]
        cur.execute(
            "SELECT count(*) AS n FROM operator_events WHERE community_id = %s",
            (community_id,),
        )
        return deliveries, cur.fetchone()["n"]


def test_foreign_community_is_refused_without_touching_it(scoped):
    client, db, payload, _, _, _ = scoped
    token, credential = _issue(db, territory="baden")
    community_id = payload["community_id"]
    before = _community_traces(db, community_id)

    response = _post_json(client, payload, token, territory="baden")

    assert response.status_code == 422
    result = response.get_json()
    assert {"code": "tenant_mismatch"} in result["diagnostics"]
    assert result["community_id"] is None
    assert _community_traces(db, community_id) == before
    assert db.list_calculated_values_deliveries("dietikon") == []
    assert [
        (event["event"], event["outcome_status"]) for event in _events(db, credential)
    ] == [("completed", 422), ("received", None)]


@pytest.mark.parametrize("ownerless", [True, False])
def test_unverified_community_is_refused_without_linking_it(scoped, ownerless):
    client, db, payload, _, token, credential = scoped
    community_id = "ownerless-community" if ownerless else "missing-community"
    if ownerless:
        with db.get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                "INSERT INTO communities (community_id, name) VALUES (%s, %s)",
                (community_id, "Synthetic ownerless"),
            )

    response = _post_json(client, {**payload, "community_id": community_id}, token)

    assert response.status_code == 422
    result = response.get_json()
    assert {"code": "unknown_community"} in result["diagnostics"]
    assert result["community_id"] is None
    assert _community_traces(db, community_id) == (0, 0)
    assert [
        (event["event"], event["outcome_status"]) for event in _events(db, credential)
    ] == [("completed", 422), ("received", None)]


def test_scoped_json_route_requires_transport(scoped):
    client, db, payload, _, token, _ = scoped
    response = client.post(
        JSON.format(territory="dietikon"),
        headers=_bearer(token),
        json={"delivery": payload},
    )
    assert response.status_code == 422
    assert response.get_json()["status"] == "rejected"
    assert {"code": "unsupported_transport"} in response.get_json()["diagnostics"]
    _nothing_stored(db)


@pytest.mark.parametrize("field", ["contract_version", "format_version"])
def test_missing_required_field_is_a_diagnostic_not_a_database_error(
    scoped, caplog, field
):
    client, db, payload, _, token, credential = scoped
    incomplete = {key: value for key, value in payload.items() if key != field}

    response = _post_json(client, incomplete, token)

    assert response.status_code == 422
    assert response.get_json()["status"] == "rejected"
    assert response.get_json()["diagnostics"]
    assert "null value" not in caplog.text
    assert payload["community_id"] not in caplog.text
    _nothing_stored(db)
    assert [
        (event["event"], event["outcome_status"]) for event in _events(db, credential)
    ] == [("completed", 422), ("received", None)]


def test_existing_sender_checks_apply_to_scoped_intake(scoped):
    client, db, _, source, token, credential = scoped
    root = ET.fromstring(source)
    header = root.find("ValidatedMeteredData_HeaderInformation")
    header.remove(header.find("Sender"))
    evidence = ET.tostring(root)

    response = _post_e66(client, evidence, token)

    assert response.status_code == 422
    assert response.get_json()["status"] == "eic_rejected"
    assert response.get_json()["error"] == "sender_mismatch"
    _nothing_stored(db)
    with db.get_connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT status, reason FROM sdat_e66_rejections")
        assert cur.fetchall() == [
            {"status": "eic_rejected", "reason": "sender_mismatch"}
        ]
    assert [
        (event["event"], event["outcome_status"]) for event in _events(db, credential)
    ] == [("completed", 422), ("received", None)]


def test_existing_metering_point_checks_apply_to_scoped_intake(scoped):
    client, db, _, source, token, _ = scoped
    unknown = source.replace(b"SYNTHETIC-METER-1", b"SYNTHETIC-METER-9")
    response = _post_e66(client, unknown, token)
    assert response.status_code == 422
    _nothing_stored(db)


def test_other_territory_is_forbidden_and_audited(scoped):
    client, db, payload, source, token, credential = scoped
    for response in (
        _post_e66(client, source, token, territory="baden"),
        _post_json(client, payload, token, territory="baden"),
    ):
        assert response.status_code == 403
        assert response.get_json() == {"error": "territory_denied"}
    _nothing_stored(db)
    assert [
        (event["event"], event["capability"], event["outcome_status"])
        for event in _events(db, credential)
    ] == [
        ("refused", "metering:calculated_values", 403),
        ("refused", "metering:e66", 403),
    ]


@pytest.mark.parametrize(
    "granted,route",
    [("metering:e66", "json"), ("metering:calculated_values", "e66")],
)
def test_missing_capability_is_forbidden(scoped, granted, route):
    client, db, payload, source, _, _ = scoped
    token, credential = _issue(db, capabilities=[granted])
    if route == "json":
        response = _post_json(client, payload, token)
    else:
        response = _post_e66(client, source, token)
    assert response.status_code == 403
    assert response.get_json() == {"error": "capability_denied"}
    _nothing_stored(db)
    assert [event["outcome_status"] for event in _events(db, credential)] == [403]


def test_revoked_credential_is_unauthenticated(scoped):
    client, db, payload, source, token, credential = scoped
    assert db.revoke_utility_intake_credential(credential["key_id"], revoked_by="test")
    for response in (
        _post_e66(client, source, token),
        _post_json(client, payload, token),
    ):
        assert response.status_code == 401
        assert response.headers["WWW-Authenticate"].startswith("Bearer")
        assert response.get_json() == {"error": "invalid_credential"}
    _nothing_stored(db)
    assert _events(db, credential) == []


def test_rotated_away_secret_stops_working_and_the_new_one_works(scoped):
    client, db, _, source, old_token, credential = scoped
    new_token, new_key, digest = utility_intake.new_token()
    rotated = db.rotate_utility_intake_credential(
        credential["key_id"],
        client_id="grid",
        new_key_id=new_key,
        new_secret_hash=digest,
        actor="test",
    )
    assert rotated["rotated_from"] == credential["id"]
    assert _post_e66(client, source, old_token).status_code == 401
    _nothing_stored(db)
    assert _post_e66(client, source, new_token).status_code == 201


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Authorization": "Bearer"},
        {"Authorization": "Bearer "},
        {"Authorization": "Basic Z3JpZDpzZWNyZXQ="},
        {"Authorization": "Bearer olui_short"},
        {"Authorization": "Bearer olk_" + "a" * 43},
        {"X-API-Key": "olui_0000000000000000_" + "a" * 43},
        {"X-Admin-Token": "synthetic-admin"},
    ],
)
def test_malformed_or_foreign_credentials_are_unauthenticated(scoped, headers):
    client, db, _, source, _, credential = scoped
    response = client.post(
        E66.format(territory="dietikon"),
        headers=headers,
        data=source,
        content_type="application/xml",
    )
    assert response.status_code == 401
    assert response.headers["WWW-Authenticate"].startswith("Bearer")
    _nothing_stored(db)
    assert _events(db, credential) == []


def test_wrong_secret_for_a_known_key_is_unauthenticated(scoped, caplog):
    client, db, _, source, _, credential = scoped
    forged = f"olui_{credential['key_id']}_" + "A" * 43
    response = _post_e66(client, source, forged)
    assert response.status_code == 401
    assert "A" * 43 not in caplog.text
    _nothing_stored(db)


def test_scoped_credential_cannot_read_or_use_admin_actions(scoped):
    client, db, payload, source, token, _ = scoped
    headers = _bearer(token)
    point = "SYNTHETIC-METER-1"
    denied = [
        client.get("/admin/vnb-calculated-values/dietikon", headers=headers),
        client.post(
            "/admin/vnb-calculated-values/dietikon",
            headers=headers,
            json={"delivery": payload},
        ),
        client.post(
            "/admin/vnb-calculated-values/dietikon/e66",
            headers=headers,
            data=source,
            content_type="application/xml",
        ),
        client.post(
            f"/admin/vnb-calculated-values/dietikon/mappings/{point}",
            headers=headers,
            json={},
        ),
        client.get("/admin/utility-intake-credentials", headers=headers),
        client.post(
            "/admin/utility-intake-credentials",
            headers=headers,
            json={
                "client_id": "grid",
                "territory": "baden",
                "capabilities": ["metering:e66"],
            },
        ),
        client.get("/admin/sdat-schedules", headers=headers),
    ]
    assert [response.status_code for response in denied] == [403] * len(denied)
    for path in (E66, JSON):
        assert (
            client.get(path.format(territory="dietikon"), headers=headers).status_code
            == 405
        )
    operator = client.get(
        f"/api/operator/v1/communities/{payload['community_id']}/metering/jobs",
        headers=headers,
    )
    assert operator.status_code == 401
    assert client.get("/utility/dashboard", headers=headers).status_code == 302
    _nothing_stored(db)
    assert len(db.list_utility_intake_credentials()) == 1


def test_runtime_store_rejects_unknown_capabilities_and_scopes(scoped):
    _, db, _, _, _, _ = scoped
    for capabilities in ([], ["metering:read"], ["metering:e66", "admin"]):
        with pytest.raises(ValueError):
            _issue(db, capabilities=capabilities)
    for kwargs in ({"territory": "nowhere"}, {"client_id": "missing"}):
        with pytest.raises(db.UtilityIntakeScopeInvalid):
            _issue(db, **kwargs)
    with pytest.raises(errors.CheckViolation), db.get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """INSERT INTO utility_intake_credentials
                   (key_id, client_id, territory, capabilities, secret_hash, created_by)
                   VALUES ('ffffffffffffffff', 'grid', 'dietikon', ARRAY['admin'], %s, 'test')""",
                ("0" * 64,),
            )


def test_scoped_retry_never_replays_a_legacy_linked_refusal(scoped, monkeypatch):
    """A refusal stored before the upgrade linked the unverified community."""
    import vnb_calculated_values

    client, db, payload, _, token, _ = scoped
    community_id = "ownerless-community"
    with db.get_connection() as conn, conn.cursor() as cur:
        cur.execute(
            "INSERT INTO communities (community_id, name) VALUES (%s, %s)",
            (community_id, "Synthetic ownerless"),
        )
    delivery = {**payload, "community_id": community_id}

    def legacy_refused_fingerprint(fingerprint, payload, transport, diagnostics, *_):
        identity = {
            "normalized_fingerprint": fingerprint,
            "refused_payload": payload,
            "diagnostics": diagnostics,
        }
        encoded = json.dumps(
            identity, sort_keys=True, separators=(",", ":"), default=str
        ).encode()
        return hashlib.sha256(encoded).hexdigest()

    save = db.save_calculated_values_delivery

    def legacy_save(stored, **kwargs):
        return save({**stored, "community_id": community_id}, **kwargs)

    with monkeypatch.context() as legacy:
        legacy.setattr(
            vnb_calculated_values, "_refused_fingerprint", legacy_refused_fingerprint
        )
        legacy.setattr(db, "save_calculated_values_delivery", legacy_save)
        assert _post_json(client, delivery, token).status_code == 422
    assert _community_traces(db, community_id)[0] == 1

    response = _post_json(client, delivery, token)

    assert response.status_code == 422
    result = response.get_json()
    assert result["community_id"] is None
    assert not result.get("replayed")
    assert {"code": "unknown_community"} in result["diagnostics"]


@pytest.mark.parametrize(
    "quantity", ["1e9999999999999999999", "1e-9999999999999999999"]
)
def test_quantity_beyond_decimal_range_is_a_diagnostic(scoped, quantity):
    client, db, payload, _, token, credential = scoped
    records = [dict(record) for record in payload["records"]]
    records[0]["value"] = "QUANTITY"
    body = json.dumps(
        {"delivery": {**payload, "records": records}, "transport": "file"}
    ).replace('"QUANTITY"', quantity)

    response = client.post(
        JSON.format(territory="dietikon"),
        headers=_bearer(token),
        data=body,
        content_type="application/json",
    )

    assert response.status_code == 422
    result = response.get_json()
    assert result["status"] == "partially_invalid"
    assert {"code": "invalid_interval"} in result["diagnostics"]
    assert db.get_metering_point_reading_stats()["total_readings"] == 0
    assert [
        (event["event"], event["outcome_status"]) for event in _events(db, credential)
    ] == [("completed", 422), ("received", None)]
