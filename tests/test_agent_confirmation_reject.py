"""An admin can reject a pending agent request (#1065)."""

from pathlib import Path

import pytest

from tests import operator_contract_helpers as helpers
from tests.test_agent_confirmation import prepare
from tests.test_operator_previews import MEMBERSHIP, SCENARIOS

interest_database = helpers.interest_database
operator_http = helpers.operator_http
pytestmark = pytest.mark.integration

CSRF = {"X-CSRF-Token": "csrf"}
BUSINESS_TABLES = (
    "vnb_submission_cases",
    "vnb_mutation_cases",
    "vnb_mutation_events",
)


def _kind(suffix):
    return "formation" if suffix.startswith("/formation") else "membership"


def _count(http, sql, *params):
    with http.db.get_connection() as conn, conn.cursor() as cur:
        cur.execute(sql, params)
        return cur.fetchone()["n"]


def _business_rows(http):
    return sum(
        _count(http, f"SELECT count(*) AS n FROM {table}") for table in BUSINESS_TABLES
    )


def _events(http, event_type):
    with http.db.get_connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT * FROM operator_events WHERE event_type=%s", (event_type,))
        return cur.fetchall()


@pytest.mark.parametrize("suffix,payload", SCENARIOS)
def test_rejection_records_the_admin_and_blocks_confirmation(
    operator_http, suffix, payload
):
    http = operator_http
    prepare(http)
    pending = http.request("POST", suffix, json=payload).json
    reject = pending["confirmation_url"] + "/reject"

    assert http.client.post(reject).status_code == 403  # no CSRF token
    rejected = http.client.post(reject, headers=CSRF)
    assert rejected.status_code == 200
    assert rejected.json["state"] == "rejected"

    with http.db.get_connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT * FROM agent_confirmation_requests")
        row = cur.fetchone()
    assert row["state"] == "rejected"
    assert row["rejected_by"] == "contract-admin"
    assert row["rejected_at"] is not None
    assert row["confirmed_by"] is None and row["result"] is None
    (event,) = _events(http, _kind(suffix) + ".confirmation.rejected")
    assert event["aggregate_id"] == pending["request_id"]
    assert event["payload"] == {
        "request_id": pending["request_id"],
        "state": "rejected",
    }
    assert event["actor"]["initiating_client_id"] == http.credential["id"]
    assert event["actor"]["rejecting_building_id"] == "contract-admin"

    # Neither a later confirmation nor a second rejection changes anything.
    confirmed = http.client.post(pending["confirmation_url"], headers=CSRF)
    assert confirmed.status_code == 409
    assert confirmed.json["state"] == "rejected"
    again = http.client.post(reject, headers=CSRF)
    assert again.status_code == 200
    assert again.json["state"] == "rejected"
    assert len(_events(http, _kind(suffix) + ".confirmation.rejected")) == 1
    assert _business_rows(http) == 0


@pytest.mark.parametrize("suffix,payload", SCENARIOS)
def test_the_agent_learns_of_the_rejection_by_replaying(operator_http, suffix, payload):
    from tests.test_operator_contract import load_contract

    http = operator_http
    prepare(http)
    pending = http.request("POST", suffix, json=payload).json
    http.client.post(pending["confirmation_url"] + "/reject", headers=CSRF)

    replay = http.request("POST", suffix, json=payload)

    assert replay.status_code == 202
    assert replay.json["state"] == "rejected"
    assert replay.json["request_id"] == pending["request_id"]
    helpers.validate_response(
        load_contract(),
        "/api/operator/v1/communities/{community_id}" + suffix,
        "post",
        replay,
    )


@pytest.mark.parametrize("state", ["rejected", "expired"])
def test_a_settled_membership_replay_survives_changed_facts(operator_http, state):
    http = operator_http
    prepare(http)
    pending = http.request("POST", "/membership-mutations", json=MEMBERSHIP).json
    if state == "rejected":
        http.client.post(pending["confirmation_url"] + "/reject", headers=CSRF)
    else:
        with http.db.get_connection() as conn, conn.cursor() as cur:
            cur.execute("UPDATE agent_confirmation_requests SET state='expired'")
    with http.db.get_connection() as conn, conn.cursor() as cur:
        # The participant's facts move on; today's preview has a new fingerprint.
        cur.execute(
            """UPDATE community_members SET access_roles='["documents"]'
               WHERE building_id='contract-admin'"""
        )
    preview = http.request(
        "POST",
        "/membership-mutations",
        json=MEMBERSHIP,
        query_string={"dry_run": "true"},
    )
    assert preview.json["payload_fingerprint"] != pending["payload_fingerprint"]

    replay = http.request("POST", "/membership-mutations", json=MEMBERSHIP)

    assert replay.status_code == 202
    assert replay.json["state"] == state
    assert replay.json["request_id"] == pending["request_id"]
    assert replay.json["payload_fingerprint"] == pending["payload_fingerprint"]
    corrected = {**MEMBERSHIP, "after": {"role": "admin"}}
    assert (
        http.request("POST", "/membership-mutations", json=corrected).status_code == 409
    )
    other, credential = http.credential_headers(["membership.mutate"])
    with http.db.get_connection() as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE operator_api_clients SET actor_kind='agent' WHERE id=%s",
            (credential["id"],),
        )
    assert (
        http.request(
            "POST", "/membership-mutations", json=MEMBERSHIP, headers=other
        ).status_code
        == 409
    )
    with http.db.get_connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT count(*) AS n FROM agent_confirmation_requests")
        assert cur.fetchone()["n"] == 1
    assert _business_rows(http) == 0


@pytest.mark.parametrize("state", ["rejected", "expired"])
def test_a_settled_replay_compares_json_types(operator_http, state):
    http = operator_http
    prepare(http)
    original = {**MEMBERSHIP, "after": {"access_roles": [True]}}
    pending = http.request("POST", "/membership-mutations", json=original)
    assert pending.status_code == 202
    pending = pending.json
    if state == "rejected":
        http.client.post(pending["confirmation_url"] + "/reject", headers=CSRF)
    else:
        with http.db.get_connection() as conn, conn.cursor() as cur:
            cur.execute("UPDATE agent_confirmation_requests SET state='expired'")

    # 1 == True in Python, but it is another JSON payload.
    retyped = {**MEMBERSHIP, "after": {"access_roles": [1]}}
    assert (
        http.request("POST", "/membership-mutations", json=retyped).status_code == 409
    )
    assert (
        http.request("POST", "/membership-mutations", json=original).json["state"]
        == state
    )


def test_a_command_postgres_renormalizes_still_replays(operator_http):
    http = operator_http
    prepare(http)
    # JSONB stores 1e20 as 100000000000000000000.
    original = {**MEMBERSHIP, "after": {"access_roles": [1e20]}}
    pending = http.request("POST", "/membership-mutations", json=original)
    assert pending.status_code == 202, pending.json
    pending = pending.json
    assert http.request("POST", "/membership-mutations", json=original).json == pending
    http.client.post(pending["confirmation_url"] + "/reject", headers=CSRF)

    replay = http.request("POST", "/membership-mutations", json=original)

    assert replay.status_code == 202
    assert replay.json["state"] == "rejected"
    retyped = {**MEMBERSHIP, "after": {"access_roles": [True]}}
    assert (
        http.request("POST", "/membership-mutations", json=retyped).status_code == 409
    )


def _nested(depth):
    value = []
    for _ in range(depth):
        value = [value]
    return value


# 600 levels decode as JSON but are too deep for dataclasses.asdict to copy.
@pytest.mark.parametrize(
    "value", ["\u0000", float("nan"), _nested(600)], ids=["nul", "nan", "deep"]
)
@pytest.mark.parametrize("state", ["new", "awaiting_confirmation", "rejected"])
def test_a_command_jsonb_cannot_hold_is_a_conflict(operator_http, value, state):
    http = operator_http
    prepare(http)
    if state != "new":
        pending = http.request("POST", "/membership-mutations", json=MEMBERSHIP).json
        if state == "rejected":
            http.client.post(pending["confirmation_url"] + "/reject", headers=CSRF)
    before = _count(http, "SELECT count(*) AS n FROM agent_confirmation_requests")

    response = http.request(
        "POST",
        "/membership-mutations",
        json={**MEMBERSHIP, "after": {"access_roles": [value]}},
    )

    assert response.status_code == 409
    assert response.json["code"] == "conflict"
    assert (
        _count(http, "SELECT count(*) AS n FROM agent_confirmation_requests") == before
    )
    if state != "new":
        replay = http.request("POST", "/membership-mutations", json=MEMBERSHIP)
        assert replay.json["state"] == state


def test_a_rejected_mutation_id_stays_bound(operator_http):
    http = operator_http
    prepare(http)
    pending = http.request("POST", "/membership-mutations", json=MEMBERSHIP).json
    http.client.post(pending["confirmation_url"] + "/reject", headers=CSRF)

    corrected = {**MEMBERSHIP, "after": {"role": "admin"}}
    assert (
        http.request("POST", "/membership-mutations", json=corrected).status_code == 409
    )

    renewed = http.request(
        "POST",
        "/membership-mutations",
        json={**corrected, "mutation_id": "preview-change-2"},
    )
    assert renewed.status_code == 202
    assert renewed.json["state"] == "awaiting_confirmation"
    assert renewed.json["request_id"] != pending["request_id"]


@pytest.mark.parametrize("prior", ["confirmed", "expired"])
def test_a_settled_request_cannot_be_rejected(operator_http, prior):
    http = operator_http
    prepare(http)
    pending = http.request("POST", "/formation/submissions", json={}).json
    if prior == "confirmed":
        assert (
            http.client.post(pending["confirmation_url"], headers=CSRF).status_code
            == 200
        )
    else:
        with http.db.get_connection() as conn, conn.cursor() as cur:
            # Past the deadline but not yet swept: the lock decides.
            cur.execute(
                "UPDATE agent_confirmation_requests SET expires_at=now()-interval '1 second'"
            )

    response = http.client.post(pending["confirmation_url"] + "/reject", headers=CSRF)

    assert response.status_code == 409
    assert response.json["state"] == prior
    assert _events(http, "formation.confirmation.rejected") == []
    if prior == "expired":
        assert len(_events(http, "formation.confirmation.expired")) == 1


@pytest.mark.parametrize("prior", ["confirmed", "expired", "rejected"])
@pytest.mark.parametrize("action", ["confirm", "reject"])
def test_a_form_post_returns_to_the_page_whatever_settled_it(
    operator_http, action, prior
):
    # CodeRabbit on #1116: an admin whose page went stale got raw JSON.
    http = operator_http
    prepare(http)
    pending = http.request("POST", "/formation/submissions", json={}).json
    url = pending["confirmation_url"]
    if prior == "confirmed":
        assert http.client.post(url, headers=CSRF).status_code == 200
    elif prior == "rejected":
        assert http.client.post(url + "/reject", headers=CSRF).status_code == 200
    else:
        with http.db.get_connection() as conn, conn.cursor() as cur:
            # Past the deadline but not yet swept: the lock decides.
            cur.execute(
                "UPDATE agent_confirmation_requests SET expires_at=now()-interval '1 second'"
            )

    target = url if action == "confirm" else url + "/reject"
    response = http.client.post(target, data={"csrf_token": "csrf"})

    assert response.status_code == 303
    assert response.headers["Location"] == url
    with http.db.get_connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT state FROM agent_confirmation_requests")
        assert cur.fetchone()["state"] == prior


def test_only_a_confirmed_admin_can_reject(operator_http):
    http = operator_http
    prepare(http)
    pending = http.request("POST", "/formation/submissions", json={}).json
    reject = pending["confirmation_url"] + "/reject"
    with http.db.get_connection() as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE community_members SET role='member',access_roles='[\"documents\"]'"
        )
    assert http.client.post(reject, headers=CSRF).status_code == 403
    with http.client.session_transaction() as session:
        session.pop("dashboard_building_id")
    assert http.client.post(reject, headers=CSRF).status_code == 403
    with http.db.get_connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT state FROM agent_confirmation_requests")
        assert cur.fetchone()["state"] == "awaiting_confirmation"


@pytest.mark.parametrize("suffix,payload", SCENARIOS)
def test_confirmation_racing_rejection_has_one_outcome(
    operator_http, monkeypatch, suffix, payload
):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    http = operator_http
    prepare(http)
    pending = http.request("POST", suffix, json=payload).json
    barrier = Barrier(2)

    def decide(path):
        client = http.app.test_client()
        with client.session_transaction() as session:
            session["dashboard_building_id"] = "contract-admin"
            session["dashboard_csrf_token"] = "csrf"
        barrier.wait(timeout=10)
        return client.post(path, headers=CSRF)

    paths = [pending["confirmation_url"], pending["confirmation_url"] + "/reject"]
    with ThreadPoolExecutor(2) as executor:
        confirm, reject = executor.map(decide, paths)

    with http.db.get_connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT state FROM agent_confirmation_requests")
        state = cur.fetchone()["state"]
    assert state in ("confirmed", "rejected")
    assert confirm.json["state"] == reject.json["state"] == state
    assert (confirm.status_code, reject.status_code) == (
        (200, 409) if state == "confirmed" else (409, 200)
    )
    rejections = _events(http, _kind(suffix) + ".confirmation.rejected")
    assert len(rejections) == (state == "rejected")
    if state == "rejected":
        assert _business_rows(http) == 0
    else:
        assert _business_rows(http) >= 1


def _page(http, locale="de_CH"):
    from jinja2 import FileSystemLoader

    http.app.jinja_loader = FileSystemLoader(
        Path(__file__).resolve().parents[1] / "templates"
    )
    http.app.config.update(
        BABEL_DEFAULT_LOCALE=locale,
        BABEL_TRANSLATION_DIRECTORIES=str(
            Path(__file__).resolve().parents[1] / "translations"
        ),
    )
    prepare(http)
    http.app.jinja_env.globals.update(supported_locales={}, current_locale="de-CH")


def test_the_page_offers_reject_next_to_confirm(operator_http):
    http = operator_http
    _page(http)
    pending = http.request("POST", "/membership-mutations", json=MEMBERSHIP).json
    html = http.client.get(pending["confirmation_url"]).get_data(as_text=True)
    assert "Anfrage bestätigen" in html
    assert "Anfrage ablehnen" in html
    assert f'action="{pending["confirmation_url"]}/reject"' in html
    assert html.count('name="csrf_token" value="csrf"') == 2

    rejected = http.client.post(
        pending["confirmation_url"] + "/reject", data={"csrf_token": "csrf"}
    )
    assert rejected.status_code == 303
    assert rejected.headers["Location"] == pending["confirmation_url"]
    html = http.client.get(pending["confirmation_url"]).get_data(as_text=True)
    assert "Diese Anfrage wurde abgelehnt." in html
    assert "<form" not in html.split("</h1>", 1)[1].split("</section>", 1)[0]


@pytest.mark.parametrize("state", ["rejected", "expired"])
def test_a_settled_membership_page_asks_for_a_new_mutation_id(operator_http, state):
    http = operator_http
    _page(http)
    pending = http.request("POST", "/membership-mutations", json=MEMBERSHIP).json
    if state == "rejected":
        http.client.post(pending["confirmation_url"] + "/reject", headers=CSRF)
    else:
        with http.db.get_connection() as conn, conn.cursor() as cur:
            cur.execute("UPDATE agent_confirmation_requests SET state='expired'")
    html = http.client.get(pending["confirmation_url"]).get_data(as_text=True)
    assert "neue Mutations-ID" in html
    assert "Erstellen Sie eine neue Vorschau" not in html


def test_schema_constrains_rejections(operator_http):
    import psycopg2

    http = operator_http
    prepare(http)
    pending = http.request("POST", "/formation/submissions", json={}).json
    http.db.create_tables()
    http.db.create_tables()
    with pytest.raises(psycopg2.errors.CheckViolation):
        with http.db.get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE agent_confirmation_requests SET state='rejected' WHERE request_id=%s",
                (pending["request_id"],),
            )
    with pytest.raises(psycopg2.errors.CheckViolation):
        with http.db.get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                """UPDATE agent_confirmation_requests
                   SET rejected_by='contract-admin', rejected_at=now()
                   WHERE request_id=%s""",
                (pending["request_id"],),
            )
