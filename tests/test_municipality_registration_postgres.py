# SPDX-License-Identifier: AGPL-3.0-or-later
"""Municipality claim review through Flask and PostgreSQL."""

import hashlib
import re
import smtplib
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import MagicMock, Mock
from urllib.parse import urlsplit

import psycopg2
import pytest

import email_utils
import municipality
from email_utils import send_email
from tests import security_review_fixtures
from tests import test_interest_postgres as interest_postgres_tests
from tests.mail_queue_helpers import process_mail

app_module = security_review_fixtures.app_module
interest_database = interest_postgres_tests.interest_database

pytestmark = pytest.mark.integration
ADMIN_HEADERS = {"X-Admin-Token": "synthetic-admin-credential"}
CLAIMS = "/admin/municipality-claims"
FIRST = "first@example.ch"
SECOND = "second@example.ch"
UNKNOWN = "unknown@example.ch"


@pytest.fixture
def registration(app_module, interest_database, monkeypatch):
    monkeypatch.setenv("ADMIN_TOKEN", ADMIN_HEADERS["X-Admin-Token"])
    monkeypatch.setattr(
        interest_database,
        "get_municipality_profile",
        lambda bfs: {
            261: {"name": "Synthetic", "kanton": "ZH", "population": 100},
            262: {"name": "Second Municipality", "kanton": "ZH", "population": 200},
        }.get(bfs),
    )
    sender = Mock(return_value=True)
    monkeypatch.setattr(municipality.email_utils, "send_email", sender)
    return app_module.web, interest_database, sender


def _register(client, email, bfs=261):
    return client.post(
        "/gemeinde/register", json={"bfs_number": bfs, "admin_email": email}
    )


def _request_link(client, email):
    return client.post("/gemeinde/access/request", data={"email": email})


def _page_without_nonce(response):
    return re.sub(rb' nonce="[^"]+"', b"", response.data)


def _operator(web):
    client = web.test_client()
    assert client.post("/admin/session", headers=ADMIN_HEADERS).status_code == 302
    with client.session_transaction() as state:
        csrf = state["admin_csrf"]
    return client, csrf


def _action(page, decision):
    assert page.status_code == 200
    paths = re.findall(rf'action="({CLAIMS}/\d+/{decision})"', page.text)
    assert len(paths) == 1
    return paths[0]


def _mail_link(sender):
    url = urlsplit(sender.call_args.args[2].split("\n\n")[1])
    return f"{url.path}?{url.query}"


def _assert_dashboard_locked(client):
    page = client.get("/gemeinde/dashboard")
    assert 'action="/gemeinde/access/request"' in page.text
    assert "Synthetic" not in page.text


def _race(operation, inputs):
    ready = Barrier(len(inputs))

    def attempt(value):
        ready.wait(timeout=10)
        return operation(value)

    with ThreadPoolExecutor(max_workers=len(inputs)) as pool:
        return list(pool.map(attempt, inputs))


def test_registration_does_not_unlock_dashboard_or_send_access_link(registration):
    web, db, sender = registration
    client = web.test_client()

    assert _register(client, FIRST).status_code == 200
    assert _request_link(client, FIRST).status_code == 200
    sender.assert_not_called()
    assert db.get_municipality_by_admin_email(FIRST) is None
    _assert_dashboard_locked(client)


def test_only_approved_claim_receives_links_and_public_responses_match(registration):
    web, db, sender = registration
    client = web.test_client()
    operator, csrf = _operator(web)
    approved_inbox = "First@example.ch"
    first_registration = _register(client, approved_inbox)
    assert _register(client, "First@EXAMPLE.CH").json == first_registration.json
    pending_request = _request_link(client, FIRST)
    assert process_mail(client) == {"sent": 0, "failed": 0, "total": 1}
    sender.assert_not_called()

    page = operator.get(CLAIMS)
    assert approved_inbox in page.text
    assert "Synthetic" in page.text
    assert "261" in page.text
    assert re.search(r"<time\b", page.text)
    approval = _action(page, "approve")
    assert operator.post(approval, data={"csrf_token": csrf}).status_code == 302
    assert operator.post(approval, data={"csrf_token": csrf}).status_code == 409
    sender.assert_called_once()
    assert sender.call_args.args[0] == approved_inbox
    dashboard = client.get(_mail_link(sender), follow_redirects=True)
    assert "Synthetic" in dashboard.text
    assert re.search(r">\s*Registriert\s*</span>", dashboard.text)
    assert db.get_municipality_by_admin_email(FIRST.upper())["name"] == "Synthetic"

    for email in (FIRST, UNKNOWN):
        response = _register(web.test_client(), email)
        assert response.status_code == first_registration.status_code == 200
        assert response.json == first_registration.json
    assert UNKNOWN not in operator.get(CLAIMS).text

    for email in (FIRST, UNKNOWN):
        response = _request_link(web.test_client(), email)
        assert response.status_code == pending_request.status_code == 200
        assert _page_without_nonce(response) == _page_without_nonce(pending_request)
    assert process_mail(client) == {"sent": 1, "failed": 0, "total": 2}
    assert [call.args[0] for call in sender.call_args_list] == [
        approved_inbox,
        approved_inbox,
    ]
    assert (
        "Synthetic"
        in web.test_client().get(_mail_link(sender), follow_redirects=True).text
    )


@pytest.mark.parametrize("source", ["registration", "legacy-contact"])
def test_fold_equivalent_delivery_addresses_get_separate_reviews(registration, source):
    web, db, sender = registration
    client = web.test_client()
    operator, csrf = _operator(web)
    first = "straße@bücher.ch"
    second = "strasse@bücher.ch"
    registration_response = _register(client, first)
    assert registration_response.status_code == 200
    duplicate = "straße@XN--BCHER-KVA.CH"
    assert _register(client, duplicate).json == registration_response.json

    if source == "registration":
        assert _register(client, second).json == registration_response.json
    else:

        def migrate_contact(email):
            with db.get_connection() as conn, conn.cursor() as cur:
                cur.execute("ALTER TABLE municipalities ADD COLUMN admin_email TEXT")
                cur.execute(
                    "UPDATE municipalities SET admin_email = %s WHERE bfs_number = 261",
                    (email,),
                )
            db.create_tables()

        migrate_contact(duplicate)
        migrate_contact(second)
        db.create_tables()

    page = operator.get(CLAIMS)
    assert first in page.text and second in page.text
    pending = db.list_municipality_claims_for_review()
    assert [(row["email"], row["status"]) for row in pending] == [
        (first, "pending"),
        (second, "pending"),
    ]
    assert (
        operator.post(
            f"{CLAIMS}/{pending[0]['id']}/approve", data={"csrf_token": csrf}
        ).status_code
        == 302
    )
    sender.assert_called_once()
    assert sender.call_args.args[0] == "straße@xn--bcher-kva.ch"
    assert {
        row["email"]: row["status"] for row in db.list_municipality_claims_for_review()
    } == {first: "approved", second: "pending"}


def test_approved_claim_lookup_distinguishes_no_match_from_database_unavailable(
    registration, monkeypatch
):
    web, db, sender = registration
    mid = db.save_municipality(261, "Synthetic")
    from store import municipality as claims

    client = web.test_client()
    no_match = _request_link(client, FIRST)
    assert process_mail(client) == {"sent": 0, "failed": 0, "total": 1}
    error = psycopg2.OperationalError("database temporarily unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(claims, "_get_connection", Mock(side_effect=error))
        unavailable = _request_link(client, FIRST)
        assert process_mail(client) == {"sent": 0, "failed": 1, "total": 1}
        assert unavailable.status_code == no_match.status_code == 200
        assert _page_without_nonce(unavailable) == _page_without_nonce(no_match)
        with pytest.raises(psycopg2.OperationalError) as raised:
            db.get_approved_municipality_claims_by_email(
                FIRST, municipality_id=mid, strict=True
            )
        assert raised.value is error

    assert process_mail(client) == {"sent": 0, "failed": 0, "total": 1}
    assert (
        db.get_approved_municipality_claims_by_email(
            FIRST, municipality_id=mid, strict=True
        )
        == []
    )
    sender.assert_not_called()


def test_rejection_leaves_municipality_claimable(registration):
    web, db, sender = registration
    client = web.test_client()
    operator, csrf = _operator(web)
    assert _register(client, FIRST).status_code == 200
    page = operator.get(CLAIMS)
    reject = _action(page, "reject")
    assert operator.post(reject, data={"csrf_token": csrf}).status_code == 302
    assert operator.post(reject, data={"csrf_token": csrf}).status_code == 409
    assert FIRST not in operator.get(CLAIMS).text
    assert _page_without_nonce(_request_link(client, FIRST)) == _page_without_nonce(
        _request_link(client, UNKNOWN)
    )
    sender.assert_not_called()
    assert db.get_municipality_by_admin_email(FIRST) is None
    _assert_dashboard_locked(client)

    assert _register(client, SECOND).status_code == 200
    assert SECOND in operator.get(CLAIMS).text
    with db.get_connection() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT status, reviewed_by, reviewed_at FROM municipality_claims WHERE email = %s",
            (FIRST,),
        )
        rejected = cur.fetchone()
    assert rejected["status"] == "rejected"
    assert rejected["reviewed_by"] and rejected["reviewed_at"]


@pytest.mark.parametrize("decision", ["approve", "reject"])
def test_claim_review_requires_browser_grant_and_csrf(registration, decision):
    web, db, sender = registration
    anonymous = web.test_client()
    operator, csrf = _operator(web)
    assert _register(anonymous, FIRST).status_code == 200
    assert anonymous.get(CLAIMS).status_code == 403
    action = _action(operator.get(CLAIMS), decision)

    assert anonymous.post(action, data={"csrf_token": csrf}).status_code == 403
    assert anonymous.post(action, headers=ADMIN_HEADERS).status_code == 403
    assert operator.post(action).status_code == 403
    assert operator.post(action, data={"csrf_token": "wrong"}).status_code == 403
    assert FIRST in operator.get(CLAIMS).text
    assert db.get_municipality_by_admin_email(FIRST) is None
    sender.assert_not_called()


@pytest.mark.parametrize(
    "status,email",
    [
        ("pending", FIRST),
        ("registered", FIRST),
        ("active", None),
        ("verified", FIRST),
    ],
)
def test_registration_cannot_replace_or_reset_an_existing_municipality(
    registration, status, email
):
    web, db, _ = registration
    mid = db.save_municipality(261, "Original", subdomain="original")
    operator, csrf = _operator(web)
    if email:
        assert _register(web.test_client(), email).status_code == 200
        approval = _action(operator.get(CLAIMS), "approve")
        assert operator.post(approval, data={"csrf_token": csrf}).status_code == 302
    assert db.update_municipality_status(261, status)

    assert _register(web.test_client(), SECOND).status_code == 200
    retained = db.get_municipality(municipality_id=mid)
    assert retained["onboarding_status"] == status
    assert retained["name"] == "Original"
    assert retained["subdomain"] == "original"
    assert db.get_municipality_by_admin_email(SECOND) is None
    if email:
        assert db.get_municipality_by_admin_email(email)["id"] == mid
        assert SECOND not in operator.get(CLAIMS).text
    else:
        assert SECOND in operator.get(CLAIMS).text


def test_concurrent_submissions_allow_two_claims_and_only_one_approval(registration):
    web, db, sender = registration
    assert _race(
        lambda email: _register(web.test_client(), email).status_code, [FIRST, SECOND]
    ) == [200, 200]
    # Repeated requests from an inbox keep a single pending entry.
    assert _register(web.test_client(), FIRST).status_code == 200
    operator, _ = _operator(web)
    page = operator.get(CLAIMS)
    assert FIRST in page.text and SECOND in page.text
    approvals = re.findall(rf'action="({CLAIMS}/\d+/approve)"', page.text)
    assert len(approvals) == 2

    def approve(path):
        client, csrf = _operator(web)
        return client.post(path, data={"csrf_token": csrf}).status_code

    assert sorted(_race(approve, approvals)) == [302, 409]
    sender.assert_called_once()
    approved = sender.call_args.args[0]
    other = SECOND if approved == FIRST else FIRST
    assert db.get_municipality_by_admin_email(approved)
    assert db.get_municipality_by_admin_email(other) is None
    with db.get_connection() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT status, reviewed_by, reviewed_at FROM municipality_claims WHERE email = %s",
            (approved,),
        )
        claim = cur.fetchone()
    assert claim["status"] == "approved"
    assert claim["reviewed_by"] and claim["reviewed_at"]


def test_migration_requeues_legacy_email_and_retires_old_login(registration):
    web, db, sender = registration
    mid = db.save_municipality(261, "Synthetic")
    with db.get_connection() as conn, conn.cursor() as cur:
        cur.execute(
            "ALTER TABLE municipalities ADD COLUMN IF NOT EXISTS admin_email VARCHAR(255)"
        )
        cur.execute(
            "UPDATE municipalities SET admin_email = %s WHERE id = %s", (FIRST, mid)
        )
    legacy_link = "legacy-link-before-migration-00000000"
    assert db.save_municipality_access_token(
        hashlib.sha256(legacy_link.encode()).hexdigest(), mid, 900
    )
    legacy_client = web.test_client()
    with legacy_client.session_transaction() as state:
        state["municipality_id"] = mid
    dormant_client = web.test_client()
    with dormant_client.session_transaction() as state:
        state["municipality_id"] = mid
        state["municipality_csrf_token"] = "legacy-csrf-token"

    db.create_tables()
    db.create_tables()
    # An outgoing worker could finish sending a legacy link during deployment.
    late_link = "legacy-link-after-migration-000000000"
    assert db.save_municipality_access_token(
        hashlib.sha256(late_link.encode()).hexdigest(), mid, 900
    )
    assert db.get_municipality_by_admin_email(FIRST) is None
    assert _request_link(legacy_client, FIRST).status_code == 200
    sender.assert_not_called()
    _assert_dashboard_locked(legacy_client)
    operator, csrf = _operator(web)
    page = operator.get(CLAIMS)
    assert FIRST in page.text
    approval = _action(page, "approve")
    assert operator.post(approval, data={"csrf_token": csrf}).status_code == 302

    db.create_tables()
    assert db.get_municipality_by_admin_email(FIRST)["id"] == mid
    assert (
        dormant_client.post(
            "/gemeinde/logout", data={"csrf_token": "legacy-csrf-token"}
        ).status_code
        == 401
    )
    _assert_dashboard_locked(dormant_client)
    exchange = legacy_client.get(f"/gemeinde/access/{legacy_link}")
    assert exchange.location.endswith("/gemeinde/dashboard?access=invalid")
    exchange = legacy_client.get(f"/gemeinde/access/{late_link}")
    assert exchange.location.endswith("/gemeinde/dashboard?access=invalid")
    assert (
        "Synthetic"
        in web.test_client().get(_mail_link(sender), follow_redirects=True).text
    )


def test_one_inbox_can_request_links_for_each_approved_municipality(registration):
    web, db, sender = registration
    client = web.test_client()
    operator, csrf = _operator(web)
    for bfs in (261, 262):
        assert _register(client, FIRST, bfs).status_code == 200
        approval = _action(operator.get(CLAIMS), "approve")
        assert operator.post(approval, data={"csrf_token": csrf}).status_code == 302
    sender.reset_mock()

    response = _request_link(client, FIRST)
    unknown = _request_link(client, UNKNOWN)
    assert response.status_code == unknown.status_code == 200
    assert _page_without_nonce(response) == _page_without_nonce(unknown)
    assert process_mail(client) == {"sent": 1, "failed": 0, "total": 2}
    assert [call.args[0] for call in sender.call_args_list] == [FIRST]
    with db.get_connection() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT public_payload FROM scheduled_emails WHERE status = 'pending'"
        )
        assert [row["public_payload"]["municipality_id"] for row in cur.fetchall()] == [
            db.get_municipality(bfs_number=262)["id"]
        ]
    assert process_mail(client) == {"sent": 1, "failed": 0, "total": 1}
    assert [call.args[0] for call in sender.call_args_list] == [FIRST, FIRST]
    dashboards = []
    for call in sender.call_args_list:
        url = urlsplit(call.args[2].split("\n\n")[1])
        dashboard = web.test_client().get(
            f"{url.path}?{url.query}", follow_redirects=True
        )
        dashboards.append(dashboard.text)
    assert "Synthetic" in dashboards[0]
    assert "Second Municipality" in dashboards[1]


def test_a_retried_municipality_link_does_not_hold_back_the_next(registration):
    web, db, sender = registration
    client = web.test_client()
    operator, csrf = _operator(web)
    for bfs in (261, 262):
        assert _register(client, FIRST, bfs).status_code == 200
        approval = _action(operator.get(CLAIMS), "approve")
        assert operator.post(approval, data={"csrf_token": csrf}).status_code == 302
    sender.reset_mock()
    sender.side_effect = [False, True, True]

    assert _request_link(client, FIRST).status_code == 200
    assert process_mail(client)["sent"] == 0
    with db.get_connection() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT retry_count, public_payload FROM scheduled_emails
            WHERE status = 'pending' ORDER BY id
            """
        )
        pending = [
            (row["retry_count"], row["public_payload"]["municipality_id"])
            for row in cur.fetchall()
        ]
    first, second = (db.get_municipality(bfs_number=bfs)["id"] for bfs in (261, 262))
    # The retry keeps its own count; the next municipality starts fresh.
    assert pending == [(1, first), (0, second)]

    assert process_mail(client) == {"sent": 2, "failed": 0, "total": 2}
    dashboards = [
        web.test_client().get(_mail_link_from(call), follow_redirects=True).text
        for call in sender.call_args_list[1:]
    ]
    assert sorted("Synthetic" in page for page in dashboards) == [False, True]
    assert sorted("Second Municipality" in page for page in dashboards) == [
        False,
        True,
    ]


def _mail_link_from(call):
    url = urlsplit(call.args[2].split("\n\n")[1])
    return f"{url.path}?{url.query}"


@pytest.mark.parametrize("source", ["registration", "legacy-contact", "existing-claim"])
def test_approved_email_lookup_uses_the_same_key_for_new_and_migrated_claims(
    registration, source
):
    web, db, sender = registration
    client = web.test_client()
    operator, csrf = _operator(web)
    delivery = "İnfo@xn--bcher-kva.ch"
    if source == "registration":
        assert _register(client, delivery).status_code == 200
    else:
        mid = db.save_municipality(261, "Synthetic")
        with db.get_connection() as conn, conn.cursor() as cur:
            if source == "legacy-contact":
                cur.execute("ALTER TABLE municipalities ADD COLUMN admin_email TEXT")
                cur.execute(
                    "UPDATE municipalities SET admin_email = %s WHERE id = %s",
                    (delivery, mid),
                )
            else:
                cur.execute(
                    "ALTER TABLE municipality_claims DROP COLUMN IF EXISTS email_key CASCADE"
                )
                cur.execute(
                    "INSERT INTO municipality_claims (municipality_id, email) VALUES (%s, %s)",
                    (mid, delivery),
                )
        db.create_tables()
        db.create_tables()

    approval = _action(operator.get(CLAIMS), "approve")
    assert operator.post(approval, data={"csrf_token": csrf}).status_code == 302
    sender.reset_mock()

    assert _request_link(client, "info@bücher.ch").status_code == 200
    assert process_mail(client) == {"sent": 0, "failed": 0, "total": 1}
    sender.assert_not_called()
    assert _request_link(client, "i̇nfo@BÜCHER.CH").status_code == 200
    assert process_mail(client) == {"sent": 1, "failed": 0, "total": 1}
    sender.assert_called_once()
    assert sender.call_args.args[0] == "İnfo@xn--bcher-kva.ch"


def test_malformed_legacy_claim_can_be_rejected_but_not_approved(registration):
    web, db, sender = registration
    operator, csrf = _operator(web)
    mid = db.save_municipality(261, "Synthetic")
    with db.get_connection() as conn, conn.cursor() as cur:
        cur.execute("ALTER TABLE municipalities ADD COLUMN admin_email TEXT")
        cur.execute(
            "UPDATE municipalities SET admin_email = %s WHERE id = %s",
            ("former-contact", mid),
        )
    db.create_tables()

    page = operator.get(CLAIMS)
    rejection = _action(page, "reject")
    approval = rejection.removesuffix("/reject") + "/approve"
    sender.return_value = False
    refused = operator.post(approval, data={"csrf_token": csrf})
    assert refused.status_code == 409
    invalid_email = "Diese Anfrage hat eine ungültige E-Mail-Adresse."
    assert f'role="alert">{invalid_email}</p>' in refused.text
    sender.assert_not_called()
    with db.get_connection() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT c.email_key, c.status, c.reviewed_by, c.reviewed_at, m.onboarding_status
            FROM municipality_claims AS c
            JOIN municipalities AS m ON m.id = c.municipality_id
            WHERE m.id = %s
            """,
            (mid,),
        )
        assert dict(cur.fetchone()) == {
            "email_key": None,
            "status": "pending",
            "reviewed_by": None,
            "reviewed_at": None,
            "onboarding_status": "pending",
        }

    assert "former-contact" in page.text
    assert invalid_email in page.text
    assert approval not in page.text
    assert operator.post(rejection, data={"csrf_token": csrf}).status_code == 302
    assert "former-contact" not in operator.get(CLAIMS).text

    sender.return_value = True
    current = "current@example.ch"
    assert _register(web.test_client(), current).status_code == 200
    page = operator.get(CLAIMS)
    assert current in page.text
    assert (
        operator.post(_action(page, "approve"), data={"csrf_token": csrf}).status_code
        == 302
    )
    sender.assert_called_once()
    assert sender.call_args.args[0] == current
    assert db.get_municipality_by_admin_email(current)["id"] == mid


def test_operator_can_retry_delivery_without_reviewing_the_claim_again(registration):
    web, db, sender = registration
    operator, csrf = _operator(web)
    anonymous = web.test_client()
    assert _register(anonymous, FIRST).status_code == 200
    approval = _action(operator.get(CLAIMS), "approve")
    resend = approval.removesuffix("/approve") + "/resend"

    assert operator.post(resend, data={"csrf_token": csrf}).status_code == 404
    sender.assert_not_called()

    sender.return_value = False
    failure = operator.post(approval, data={"csrf_token": csrf})
    assert failure.status_code == 503
    assert "Der Zugangslink konnte nicht gesendet werden." in failure.text
    assert resend in failure.text
    assert _action(operator.get(CLAIMS), "resend") == resend

    def reviewed_claim():
        with db.get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT status, reviewed_at, reviewed_by FROM municipality_claims WHERE email = %s",
                (FIRST,),
            )
            return dict(cur.fetchone())

    decision = reviewed_claim()
    assert decision["status"] == "approved"
    assert operator.post(approval, data={"csrf_token": csrf}).status_code == 409
    assert anonymous.post(resend, data={"csrf_token": csrf}).status_code == 403
    assert anonymous.post(resend, headers=ADMIN_HEADERS).status_code == 403
    assert operator.post(resend).status_code == 403
    assert operator.post(resend, data={"csrf_token": "wrong"}).status_code == 403
    sender.assert_called_once()

    assert operator.post(resend, data={"csrf_token": csrf}).status_code == 503
    sender.return_value = True
    assert operator.post(resend, data={"csrf_token": csrf}).status_code == 302
    assert [call.args[0] for call in sender.call_args_list] == [FIRST, FIRST, FIRST]
    assert reviewed_claim() == decision
    assert "Synthetic" in anonymous.get(_mail_link(sender), follow_redirects=True).text


@pytest.mark.parametrize(
    "email, expected_status",
    [("Strasse@bücher.ch", 302), ("straße@bücher.ch", 503)],
)
def test_claim_delivery_through_relay_without_smtputf8(
    registration, monkeypatch, email, expected_status
):
    web, db, sender = registration
    sender.side_effect = send_email
    smtp = MagicMock()
    smtp.has_extn.return_value = False
    send_message = smtplib.SMTP.send_message
    smtp.send_message.side_effect = lambda message: send_message(smtp, message)
    relay = MagicMock()
    smtp.data_reply_missing = False
    relay.return_value = smtp
    monkeypatch.setattr(email_utils, "EMAIL_ENABLED", True)
    monkeypatch.setattr(email_utils, "_DeliverySMTP", relay)
    operator, csrf = _operator(web)
    assert _register(web.test_client(), email).status_code == 200
    approval = _action(operator.get(CLAIMS), "approve")

    assert (
        operator.post(approval, data={"csrf_token": csrf}).status_code
        == expected_status
    )
    assert db.get_municipality_by_admin_email(email)["admin_email"] == email
    resend = _action(operator.get(CLAIMS), "resend")
    assert (
        operator.post(resend, data={"csrf_token": csrf}).status_code == expected_status
    )
    if expected_status == 302:
        assert [call.args[1] for call in smtp.sendmail.call_args_list] == [
            ["Strasse@xn--bcher-kva.ch"],
            ["Strasse@xn--bcher-kva.ch"],
        ]
    else:
        smtp.sendmail.assert_not_called()


def test_dashboard_keeps_session_during_database_failure(registration, monkeypatch):
    web, db, sender = registration
    client = web.test_client()
    operator, csrf = _operator(web)
    assert _register(client, FIRST).status_code == 200
    approval = _action(operator.get(CLAIMS), "approve")
    assert operator.post(approval, data={"csrf_token": csrf}).status_code == 302
    assert client.get(_mail_link(sender)).status_code == 302
    with client.session_transaction() as state:
        valid_session = dict(state)

    with monkeypatch.context() as patch:
        patch.setattr(
            db,
            "get_connection",
            Mock(
                side_effect=psycopg2.OperationalError(
                    "database temporarily unavailable"
                )
            ),
        )
        unavailable = client.get("/gemeinde/dashboard")
    with client.session_transaction() as state:
        assert (unavailable.status_code, dict(state)) == (503, valid_session)
    assert "Synthetic" in client.get("/gemeinde/dashboard").text

    with db.get_connection() as conn, conn.cursor() as cur:
        cur.execute("UPDATE municipality_claims SET status = 'rejected'")
    _assert_dashboard_locked(client)
    with client.session_transaction() as state:
        assert "municipality_id" not in state
        assert "municipality_claim_id" not in state
        assert "municipality_csrf_token" not in state


def test_access_link_can_be_retried_after_claim_lookup_failure(registration):
    web, db, sender = registration
    client = web.test_client()
    operator, csrf = _operator(web)
    assert _register(client, FIRST).status_code == 200
    approval = _action(operator.get(CLAIMS), "approve")
    assert operator.post(approval, data={"csrf_token": csrf}).status_code == 302
    link = _mail_link(sender)

    with db.get_connection() as conn, conn.cursor() as cur:
        cur.execute("ALTER TABLE municipality_claims RENAME TO unavailable_claims")
    unavailable = client.get(link)
    with db.get_connection() as conn, conn.cursor() as cur:
        cur.execute("ALTER TABLE unavailable_claims RENAME TO municipality_claims")

    recovered = client.get(link)
    assert (unavailable.status_code, recovered.location) == (503, "/gemeinde/dashboard")
    assert unavailable.headers["Cache-Control"] == "no-store"
    assert unavailable.headers["Referrer-Policy"] == "no-referrer"
    assert "Synthetic" in client.get("/gemeinde/dashboard").text
    replay = client.get(link)
    assert replay.location == "/gemeinde/dashboard?access=invalid"


def test_public_access_queue_sends_only_to_approved_claims(registration):
    web, db, sender = registration
    pending = "pending@example.ch"
    rejected = "rejected@example.ch"
    assert db.submit_municipality_claim(261, "Synthetic", pending)
    rejected_id = db.submit_municipality_claim(261, "Synthetic", rejected)
    assert db.review_municipality_claim(rejected_id, approve=False, reviewed_by="test")
    approved_id = db.submit_municipality_claim(262, "Second Municipality", FIRST)
    assert db.review_municipality_claim(approved_id, approve=True, reviewed_by="test")

    client = web.test_client()
    responses = [
        _request_link(client, email) for email in (pending, FIRST, rejected, UNKNOWN)
    ]
    assert {response.status_code for response in responses} == {200}
    assert len({_page_without_nonce(response) for response in responses}) == 1
    sender.assert_not_called()
    with db.get_connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT count(*) AS total FROM municipality_access_tokens")
        assert cur.fetchone()["total"] == 0

    assert process_mail(client) == {"sent": 1, "failed": 0, "total": 4}
    sender.assert_called_once()
    assert sender.call_args.args[0] == FIRST
    assert (
        "Second Municipality"
        in client.get(_mail_link(sender), follow_redirects=True).text
    )
    with db.get_connection() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT status, email, public_payload FROM scheduled_emails ORDER BY id"
        )
        assert cur.fetchall() == [
            {"status": status, "email": "", "public_payload": None}
            for status in ("cancelled", "sent", "cancelled", "cancelled")
        ]
