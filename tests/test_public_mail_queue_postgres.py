# SPDX-License-Identifier: AGPL-3.0-or-later
"""Public intake and mail delivery through Flask, PostgreSQL and Redis."""

import os
import secrets
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest.mock import Mock

import pytest

from tests import test_interest_postgres
from tests.mail_queue_helpers import process_mail
from tests.security_review_fixtures import make_web
from tests.test_recipient_mail_limits import (
    RECIPIENT,
    _post,
    _redis_mail_windows,
    _response,
)

interest_database = test_interest_postgres.interest_database

KNOWN = "known@example.ch"
UNKNOWN = "unknown@example.ch"


@pytest.fixture
def public_mail(interest_database, monkeypatch, request):
    import email_utils
    import verein_routes
    from security_extensions import limiter

    redis_url = os.environ.get("OPENLEG_TEST_MAIL_REDIS_URL")
    if not redis_url:
        pytest.skip("requires an isolated OPENLEG_TEST_MAIL_REDIS_URL")
    monkeypatch.setattr(limiter, "enabled", True)
    monkeypatch.setattr(limiter, "_key_prefix", secrets.token_hex(12))
    monkeypatch.setattr(verein_routes, "accepting_applications", lambda: True)
    monkeypatch.setattr(email_utils, "EMAIL_ENABLED", True)
    web = make_web(
        SITE_RELEASE_ENABLED=True,
        SECRET_KEY=secrets.token_hex(32),
        CRON_SECRET="mail-test",
        RATELIMIT_STORAGE_URI=redis_url,
        TRUSTED_PROXY_HOPS=getattr(request, "param", 0),
    )
    return web.test_client()


@pytest.mark.integration
def test_verein_signup_returns_same_acknowledgement_and_retries_smtp_failure(
    public_mail, interest_database, monkeypatch
):
    import email_utils

    db = interest_database
    db.confirm_verein_application(
        db.submit_verein_application(
            email=KNOWN,
            name="Ada Muster",
            affiliation="",
            locale="de_CH",
            privacy_version="test",
        )
    )
    send = Mock(side_effect=[False, True])
    monkeypatch.setattr(email_utils, "send_email", send)

    confirmed = _post(public_mail, "/verein/beitreten", 1, KNOWN)
    new = _post(public_mail, "/verein/beitreten", 2, UNKNOWN)
    assert new.status_code == confirmed.status_code == 202
    assert new.data == confirmed.data
    send.assert_not_called()
    with db.get_connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT confirmation_hash FROM verein_applications")
        assert [row["confirmation_hash"] for row in cur.fetchall()] == [None]

    assert process_mail(public_mail)["failed"] == 1
    assert process_mail(public_mail)["sent"] == 1
    assert [call.args[0] for call in send.call_args_list] == [UNKNOWN, UNKNOWN]


def _token_state(db):
    with db.get_connection() as conn, conn.cursor() as cur:
        cur.execute("""
            SELECT
              (SELECT COUNT(*) FROM dashboard_access_tokens) AS dashboard,
              (SELECT COUNT(*) FROM municipality_access_tokens) AS municipality,
              (SELECT COUNT(magic_link_token_hash) FROM utility_clients) AS utility,
              (SELECT COUNT(*) FROM tokens WHERE token_type = 'unsubscribe') AS deletion,
              (SELECT COUNT(*) FROM tokens WHERE token_type = 'verification') AS building,
              (SELECT COUNT(verification_token) FROM coverage_requests) AS coverage,
              (SELECT COUNT(*) FROM verein_applicant_access) AS verein_access,
              (SELECT COUNT(confirmation_hash) FROM verein_applications) AS verein_signup
        """)
        return cur.fetchone()


@pytest.mark.integration
@pytest.mark.parametrize(
    ("route", "counter", "path", "recipient"),
    [
        ("/dashboard/access/request", "dashboard", "/dashboard/access/", KNOWN),
        ("/gemeinde/access/request", "municipality", "/gemeinde/access/", KNOWN),
        ("/utility/login", "utility", "/utility/access/", KNOWN),
        ("/utility/register", "utility", "/utility/access/", UNKNOWN),
        ("/unsubscribe", "deletion", "/unsubscribe/", KNOWN),
        ("/api/register_anonymous", "building", "/confirm/", UNKNOWN),
        ("/api/register_full", "building", "/confirm/", UNKNOWN),
        ("/api/register_interest", "coverage", "/interest/confirm/", KNOWN),
        ("/verein/mitglied/zugang", "verein_access", "/verein/mitglied/zugang/", KNOWN),
        ("/verein/beitreten", "verein_signup", "/verein/bestaetigen/", UNKNOWN),
    ],
)
def test_public_route_queues_before_account_lookup_and_token_write(
    public_mail, interest_database, monkeypatch, route, counter, path, recipient
):
    import email_utils

    db = interest_database
    assert db.save_utility_client("known-utility", "Known", KNOWN)
    claim = db.submit_municipality_claim(2554, "Riedholz", KNOWN, kanton="SO")
    assert db.review_municipality_claim(claim, approve=True, reviewed_by="test")
    assert test_interest_postgres.save_registration(email=KNOWN, verified=True)
    assert db.save_building(
        "test-building", KNOWN, {"lat": 47.2, "lon": 8.2}, {}, verified=True
    )
    db.confirm_verein_application(
        db.submit_verein_application(
            email=KNOWN,
            name="Ada Muster",
            affiliation="",
            locale="de_CH",
            privacy_version="test",
        )
    )
    initial_tokens = _token_state(db)
    send = Mock(return_value=True)
    monkeypatch.setattr(email_utils, "send_email", send)
    lookups = (
        "get_building_by_email",
        "get_utility_client_by_email",
        "get_approved_municipality_claims_by_email",
        "request_verein_applicant_access",
        "submit_verein_application",
        "save_building",
        "save_utility_client",
    )
    with monkeypatch.context() as patch:
        for name in lookups:
            patch.setattr(db, name, Mock(side_effect=AssertionError(name)))
        known = _post(public_mail, route, 1, KNOWN)
        unknown = _post(public_mail, route, 2, UNKNOWN)
        for name in lookups:
            getattr(db, name).assert_not_called()
    assert known.status_code in (200, 202)
    assert _response(known) == _response(unknown)
    send.assert_not_called()
    assert _token_state(db) == initial_tokens
    with db.get_connection() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT email FROM scheduled_emails WHERE status = 'pending' ORDER BY id"
        )
        assert [row["email"] for row in cur.fetchall()] == [KNOWN, UNKNOWN]

    expected = (
        []
        if counter == "building"
        else ([KNOWN, UNKNOWN] if counter == "coverage" else [recipient])
    )
    assert process_mail(public_mail)["sent"] == len(expected)
    assert [call.args[0] for call in send.call_args_list] == expected
    assert _token_state(db)[counter] - initial_tokens[counter] == (
        2 if counter in ("dashboard", "deletion") else len(expected)
    )

    if counter == "building":
        assert db.get_building("test-building")["email"] == KNOWN
        assert db.save_building(
            "unconfirmed-building", KNOWN, {"lat": 47.2, "lon": 8.2}, {}
        )
        accepted = public_mail.post(
            route,
            json={
                "email": UNKNOWN,
                "profile": {
                    "building_id": "unconfirmed-building",
                    "lat": 47.2,
                    "lon": 8.2,
                },
            },
        )
        assert accepted.status_code == known.status_code
        assert _token_state(db) == initial_tokens
        assert process_mail(public_mail)["sent"] == 1
        send.assert_called_once()
        assert _token_state(db)[counter] == initial_tokens[counter] + 1
    assert all(path in call.args[2] for call in send.call_args_list)


@pytest.mark.integration
def test_overlapping_cron_calls_send_each_public_job_once(
    public_mail, interest_database, monkeypatch
):
    import email_utils

    db = interest_database
    assert db.save_utility_client("known-utility", "Known", KNOWN)
    started, release = Event(), Event()

    def deliver(*args, **kwargs):
        started.set()
        assert release.wait(timeout=10)
        return True

    send = Mock(side_effect=deliver)
    monkeypatch.setattr(email_utils, "send_email", send)
    assert _post(public_mail, "/utility/login", 1, KNOWN).status_code == 200

    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(process_mail, public_mail.application.test_client())
        try:
            assert started.wait(timeout=10)
            assert process_mail(public_mail)["total"] == 0
        finally:
            release.set()
        assert first.result(timeout=10)["sent"] == 1

    send.assert_called_once()
    with db.get_connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT status, email, public_payload FROM scheduled_emails")
        assert cur.fetchall() == [
            {"status": "sent", "email": "", "public_payload": None}
        ]


@pytest.mark.integration
def test_building_intake_retry_cannot_overwrite_a_newer_registration(
    public_mail, interest_database, monkeypatch
):
    import email_utils

    db = interest_database
    original_save = db.save_building
    save = Mock()
    send = Mock(return_value=True)
    monkeypatch.setattr(email_utils, "send_email", send)

    def save_with_first_failure(**kwargs):
        return False if save.call_count == 1 else original_save(**kwargs)

    save.side_effect = save_with_first_failure
    monkeypatch.setattr(db, "save_building", save)
    route = "/api/register_full"
    assert _post(public_mail, route, 1, KNOWN).status_code == 200
    assert _post(public_mail, route, 2, UNKNOWN).status_code == 200

    first = process_mail(public_mail)
    assert (first["failed"], first["sent"]) == (1, 1)
    assert process_mail(public_mail) == {"failed": 0, "sent": 0, "total": 1}
    assert db.get_building("test-building")["email"] == UNKNOWN
    send.assert_called_once()
    assert send.call_args.args[0] == UNKNOWN


@pytest.mark.integration
def test_verein_retry_preserves_a_newer_confirmation_link(
    public_mail, interest_database, monkeypatch
):
    import email_utils

    send = Mock(side_effect=[False, True])
    monkeypatch.setattr(email_utils, "send_email", send)
    for number in (1, 2):
        assert (
            _post(public_mail, "/verein/beitreten", number, UNKNOWN).status_code == 202
        )

    first = process_mail(public_mail)
    assert (first["failed"], first["sent"]) == (1, 1)
    assert process_mail(public_mail) == {"failed": 0, "sent": 0, "total": 1}
    assert send.call_count == 2
    latest_url = send.call_args.args[2].split("\n\n")[1]
    assert public_mail.get(latest_url).status_code == 200


@pytest.mark.integration
@pytest.mark.parametrize("referrer_remains", [True, False])
def test_registration_resolves_its_referral_at_dispatch(
    public_mail, interest_database, monkeypatch, referrer_remains
):
    import email_utils

    db = interest_database
    assert test_interest_postgres.save_registration(email=KNOWN, verified=True)
    code = db.get_referral_code("interest-building")
    send = Mock(return_value=True)
    monkeypatch.setattr(email_utils, "send_email", send)
    response = public_mail.post(
        "/api/register_full",
        json={
            "email": UNKNOWN,
            "referral_code": code,
            "profile": {"building_id": "referred", "lat": 47.2, "lon": 8.2},
        },
    )
    assert response.status_code == 200
    assert response.json["referral_link"] is None
    if not referrer_remains:
        assert db.delete_building("interest-building")

    assert process_mail(public_mail)["sent"] == 1
    send.assert_called_once()
    with db.get_connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT referrer_id FROM referrals WHERE referred_id = 'referred'")
        assert cur.fetchone() == (
            {"referrer_id": "interest-building"} if referrer_remains else None
        )


@pytest.mark.integration
@pytest.mark.parametrize(
    ("route", "repository"),
    [
        ("/dashboard/access/request", "building"),
        ("/gemeinde/access/request", "municipality"),
        ("/utility/login", "utility"),
    ],
)
def test_recipient_lookup_failure_retries_public_job(
    public_mail, interest_database, monkeypatch, route, repository
):
    from importlib import import_module

    from psycopg2 import OperationalError

    import email_utils

    db = interest_database
    assert db.save_building("lookup-building", KNOWN, {"lat": 47.2, "lon": 8.2}, {})
    claim = db.submit_municipality_claim(2554, "Riedholz", KNOWN, kanton="SO")
    assert db.review_municipality_claim(claim, approve=True, reviewed_by="test")
    assert db.save_utility_client("lookup-utility", "Known", KNOWN)
    send = Mock(return_value=True)
    monkeypatch.setattr(email_utils, "send_email", send)
    assert _post(public_mail, route, 1, KNOWN).status_code == 200

    with monkeypatch.context() as patch:
        patch.setattr(
            import_module(f"store.{repository}"),
            "_get_connection",
            Mock(side_effect=OperationalError("transient lookup failure")),
        )
        assert process_mail(public_mail) == {"failed": 1, "sent": 0, "total": 1}

    send.assert_not_called()
    with db.get_connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT status, retry_count, email FROM scheduled_emails")
        assert cur.fetchone() == {"status": "pending", "retry_count": 1, "email": KNOWN}

    assert process_mail(public_mail) == {"failed": 0, "sent": 1, "total": 1}
    send.assert_called_once()


@pytest.mark.integration
def test_older_verein_intake_cannot_replace_a_newer_application(
    public_mail, interest_database, monkeypatch
):
    import email_utils
    from store.verein import VereinUnavailable

    db = interest_database
    send = Mock(return_value=True)
    monkeypatch.setattr(email_utils, "send_email", send)
    submit = db.submit_verein_application
    save = Mock()
    monkeypatch.setattr(db, "submit_verein_application", save)

    def fail_first(**fields):
        if save.call_count == 1:
            raise VereinUnavailable("transient write failure")
        return submit(**fields)

    save.side_effect = fail_first
    for name in ("Ada Alt", "Ada Neu"):
        with public_mail.session_transaction() as session:
            session["verein_csrf"] = "test-csrf"
        assert (
            public_mail.post(
                "/verein/beitreten",
                data={
                    "email": KNOWN,
                    "name": name,
                    "csrf_token": "test-csrf",
                    "adult": "yes",
                    "independent": "yes",
                    "terms": "yes",
                },
            ).status_code
            == 202
        )

    assert process_mail(public_mail) == {"failed": 1, "sent": 1, "total": 2}
    latest_url = send.call_args.args[2].split("\n\n")[1]
    assert process_mail(public_mail) == {"failed": 0, "sent": 0, "total": 1}
    send.assert_called_once()
    with db.get_connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT name FROM verein_applications")
        assert cur.fetchone()["name"] == "Ada Neu"
    assert public_mail.get(latest_url).status_code == 200


@pytest.mark.integration
@pytest.mark.parametrize("expired_job", [False, True])
def test_completion_failure_does_not_resend_or_replace_a_delivered_link(
    public_mail, interest_database, monkeypatch, expired_job
):
    from psycopg2 import OperationalError

    import email_utils
    from store import email_queue

    send = Mock(return_value=True)
    monkeypatch.setattr(email_utils, "send_email", send)
    assert _post(public_mail, "/verein/beitreten", 1, KNOWN).status_code == 202

    with monkeypatch.context() as patch:
        patch.setattr(
            email_queue,
            "finish_public_email",
            Mock(side_effect=OperationalError("transient completion failure")),
        )
        with pytest.raises(OperationalError):
            process_mail(public_mail)

    send.assert_called_once()
    delivered_url = send.call_args.args[2].split("\n\n")[1]
    if expired_job:
        with interest_database.get_connection() as conn, conn.cursor() as cur:
            cur.execute("""
                UPDATE scheduled_emails
                SET created_at = CURRENT_TIMESTAMP - INTERVAL '25 hours'
            """)
    process_mail(public_mail)
    send.assert_called_once()
    assert public_mail.get(delivered_url).status_code == 200
    with interest_database.get_connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT status, email, public_payload FROM scheduled_emails")
        assert cur.fetchone() == {
            "status": "failed",
            "email": "",
            "public_payload": None,
        }
    assert process_mail(public_mail)["total"] == 0


@pytest.mark.integration
def test_repeated_capped_mailbox_requests_share_one_queue_slot(
    public_mail, interest_database, monkeypatch
):
    import email_utils

    assert interest_database.save_utility_client("capped-utility", "Known", KNOWN)
    assert interest_database.save_utility_client("other-utility", "Other", UNKNOWN)
    send = Mock(return_value=True)
    monkeypatch.setattr(email_utils, "send_email", send)
    route = "/utility/login"
    for number in range(1, 4):
        assert _post(public_mail, route, number, KNOWN).status_code == 200
        assert process_mail(public_mail)["sent"] == 1
    send.reset_mock()

    ack = _response(_post(public_mail, route, 4, KNOWN.upper()))
    for number in range(5, 27):
        assert _response(_post(public_mail, route, number, KNOWN)) == ack
    assert _response(_post(public_mail, route, 27, UNKNOWN)) == ack

    assert process_mail(public_mail) == {"failed": 0, "sent": 1, "total": 2}
    send.assert_called_once()
    assert send.call_args.args[0] == UNKNOWN


@pytest.mark.integration
def test_public_queue_caps_concurrent_admissions_with_the_same_acknowledgement(
    public_mail, interest_database, monkeypatch
):
    from store import email_queue

    monkeypatch.setattr(email_queue, "MAX_PENDING_PUBLIC_EMAILS", 2)
    route = "/utility/login"
    ack = _response(_post(public_mail, route, 1, KNOWN))

    def submit(number):
        client = public_mail.application.test_client()
        return _response(_post(client, route, number, f"grid{number}@example.ch"))

    with ThreadPoolExecutor(max_workers=4) as pool:
        assert list(pool.map(submit, range(2, 6))) == [ack] * 4

    with interest_database.get_connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT email FROM scheduled_emails ORDER BY id")
        queued = cur.fetchall()
    assert len(queued) == 2
    assert queued[0]["email"] == KNOWN


@pytest.mark.integration
def test_cron_scrubs_expired_public_jobs_without_dispatching_them(
    public_mail, interest_database, monkeypatch
):
    import email_utils

    db = interest_database
    assert db.save_utility_client("stale-utility", "Known", KNOWN)
    send = Mock(return_value=True)
    monkeypatch.setattr(email_utils, "send_email", send)
    assert _post(public_mail, "/utility/login", 1, KNOWN).status_code == 200
    with db.get_connection() as conn, conn.cursor() as cur:
        cur.execute("""
            UPDATE scheduled_emails
            SET created_at = CURRENT_TIMESTAMP - INTERVAL '25 hours',
                send_at = CURRENT_TIMESTAMP + INTERVAL '1 hour'
        """)

    assert process_mail(public_mail) == {"failed": 0, "sent": 0, "total": 0}
    send.assert_not_called()
    with db.get_connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT status, email, public_payload FROM scheduled_emails")
        assert cur.fetchone() == {
            "status": "cancelled",
            "email": "",
            "public_payload": None,
        }


@pytest.mark.integration
@pytest.mark.parametrize("public_mail", [0, 1], indirect=True)
def test_public_queue_limits_the_trusted_source_across_routes(
    public_mail, interest_database, monkeypatch
):
    import email_utils
    from store import email_queue

    monkeypatch.setattr(
        email_queue, "MAX_PENDING_PUBLIC_EMAILS_PER_SOURCE", 2, raising=False
    )
    monkeypatch.setattr(email_queue, "MAX_PENDING_PUBLIC_EMAILS", 6)
    assert interest_database.save_utility_client("other-source", "Other", KNOWN)
    assert interest_database.save_utility_client(
        "same-source", "Same", "blocked@example.ch"
    )
    send = Mock(return_value=True)
    monkeypatch.setattr(email_utils, "send_email", send)
    proxied = public_mail.application.config["TRUSTED_PROXY_HOPS"] == 1

    def submit(route, source, ignored, email):
        peer, forwarded = (ignored, source) if proxied else (source, ignored)
        encoding = {"json" if route == "/utility/login" else "data": {"email": email}}
        return public_mail.post(
            route,
            **encoding,
            environ_overrides={"REMOTE_ADDR": f"192.0.2.{peer}"},
            headers={"X-Forwarded-For": f"192.0.2.{forwarded}"},
            base_url="https://localhost",
        )

    assert submit("/dashboard/access/request", 1, 11, UNKNOWN).status_code == 200
    route = "/utility/login"
    ack = _response(submit(route, 1, 12, UNKNOWN))
    assert _response(submit(route, 1, 13, "blocked@example.ch")) == ack
    assert _response(submit(route, 2, 13, KNOWN)) == ack
    with interest_database.get_connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT email FROM scheduled_emails ORDER BY id")
        assert [row["email"] for row in cur.fetchall()] == [UNKNOWN, UNKNOWN, KNOWN]

    assert process_mail(public_mail) == {"failed": 0, "sent": 1, "total": 3}
    send.assert_called_once()
    assert send.call_args.args[0] == KNOWN


@pytest.mark.integration
def test_expired_duplicate_is_scrubbed_on_admission_and_fresh_request_is_sent(
    public_mail, interest_database, monkeypatch
):
    import email_utils
    from store import email_queue

    monkeypatch.setattr(email_queue, "MAX_PENDING_PUBLIC_EMAILS", 1)
    monkeypatch.setattr(
        email_queue, "MAX_PENDING_PUBLIC_EMAILS_PER_SOURCE", 1, raising=False
    )
    assert interest_database.save_utility_client("fresh-utility", "Known", KNOWN)
    send = Mock(return_value=True)
    monkeypatch.setattr(email_utils, "send_email", send)
    route = "/utility/login"
    ack = _response(_post(public_mail, route, 1, KNOWN))
    with interest_database.get_connection() as conn, conn.cursor() as cur:
        cur.execute("""
            UPDATE scheduled_emails
            SET created_at = CURRENT_TIMESTAMP - INTERVAL '25 hours'
        """)

    assert _response(_post(public_mail, route, 1, KNOWN)) == ack
    with interest_database.get_connection() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT status, email, public_payload, public_source FROM scheduled_emails ORDER BY id"
        )
        stale, fresh = cur.fetchall()
    assert stale == {
        "status": "cancelled",
        "email": "",
        "public_payload": None,
        "public_source": None,
    }
    assert fresh["status"] == "pending" and fresh["email"] == KNOWN
    assert process_mail(public_mail) == {"failed": 0, "sent": 1, "total": 1}
    send.assert_called_once()


@pytest.mark.integration
@pytest.mark.parametrize("deferred_job", ["older", "newer"])
def test_lookup_duplicates_keep_ready_job_and_latest_expiry(
    public_mail, interest_database, monkeypatch, deferred_job
):
    import email_utils
    from store import email_queue

    db = interest_database
    assert db.save_utility_client("duplicate-utility", "Known", KNOWN)
    send = Mock(return_value=True)
    monkeypatch.setattr(email_utils, "send_email", send)
    route = "/utility/login"
    assert _post(public_mail, route, 1, KNOWN).status_code == 200
    with db.get_connection() as conn, conn.cursor() as cur:
        cur.execute("""
            UPDATE scheduled_emails
            SET created_at = CURRENT_TIMESTAMP - INTERVAL '23 hours 59 minutes'
            RETURNING id
        """)
        older_id = cur.fetchone()["id"]
    assert _post(public_mail, route, 2, KNOWN).status_code == 200
    with db.get_connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT id FROM scheduled_emails WHERE id <> %s", (older_id,))
        newer_id = cur.fetchone()["id"]
        deferred_id, ready_id = (
            (older_id, newer_id) if deferred_job == "older" else (newer_id, older_id)
        )
        cur.execute(
            """
            UPDATE scheduled_emails
            SET send_at = CURRENT_TIMESTAMP + INTERVAL '59 minutes', retry_count = 1
            WHERE id = %s
            """,
            (deferred_id,),
        )

    # Coalesce before this job gets a dispatch slot, then cross the older expiry.
    with email_queue.pending_public_emails(limit=0) as jobs:
        assert jobs == []
    with db.get_connection() as conn, conn.cursor() as cur:
        cur.execute("""
            UPDATE scheduled_emails
            SET created_at = created_at - INTERVAL '2 minutes'
            WHERE status = 'pending'
        """)

    assert process_mail(public_mail) == {"failed": 0, "sent": 1, "total": 1}
    send.assert_called_once()
    with db.get_connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT id, status FROM scheduled_emails")
        assert {row["id"]: row["status"] for row in cur.fetchall()} == {
            ready_id: "sent",
            deferred_id: "cancelled",
        }


@pytest.mark.integration
def test_duplicate_lookup_preserves_retry_until_hourly_quota_resets(
    public_mail, interest_database, monkeypatch
):
    import email_utils
    from security_extensions import limiter

    db = interest_database
    assert db.save_utility_client("retry-utility", "Known", RECIPIENT)
    send = Mock(side_effect=[True, True, False, True])
    monkeypatch.setattr(email_utils, "send_email", send)
    route = "/utility/login"
    for source in (1, 2):
        assert _post(public_mail, route, source).status_code == 200
        assert process_mail(public_mail) == {"failed": 0, "sent": 1, "total": 1}
    assert _post(public_mail, route, 3).status_code == 200
    assert process_mail(public_mail) == {"failed": 1, "sent": 0, "total": 1}

    assert _post(public_mail, route, 4).status_code == 200
    assert process_mail(public_mail) == {"failed": 0, "sent": 0, "total": 1}
    assert process_mail(public_mail) == {"failed": 0, "sent": 0, "total": 0}
    assert send.call_count == 3
    with db.get_connection() as conn, conn.cursor() as cur:
        cur.execute("""
            SELECT retry_count, send_at > CURRENT_TIMESTAMP AS deferred
            FROM scheduled_emails WHERE status = 'pending'
            """)
        assert cur.fetchall() == [{"retry_count": 1, "deferred": True}]
        cur.execute("""
            UPDATE scheduled_emails SET send_at = CURRENT_TIMESTAMP
            WHERE status = 'pending'
            """)
    hourly_key, _ = _redis_mail_windows(public_mail.application)[0]
    assert limiter.storage.get_connection().delete(hourly_key) == 1

    assert process_mail(public_mail) == {"failed": 0, "sent": 1, "total": 1}
    assert process_mail(public_mail) == {"failed": 0, "sent": 0, "total": 0}
    assert [call.args[0] for call in send.call_args_list] == [RECIPIENT] * 4


@pytest.mark.integration
def test_duplicate_and_distinct_requests_both_append_before_worker_coalesces(
    public_mail, interest_database, monkeypatch
):
    import email_utils

    assert interest_database.save_utility_client("known-utility", "Known", KNOWN)
    assert interest_database.save_utility_client("other-utility", "Other", UNKNOWN)
    send = Mock(return_value=True)
    monkeypatch.setattr(email_utils, "send_email", send)
    route = "/utility/login"
    ack = _response(_post(public_mail, route, 1, KNOWN.upper()))
    assert _response(_post(public_mail, route, 1, KNOWN)) == ack
    assert _response(_post(public_mail, route, 1, UNKNOWN)) == ack
    send.assert_not_called()
    with interest_database.get_connection() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT COUNT(*) AS total FROM scheduled_emails WHERE status = 'pending'"
        )
        assert cur.fetchone()["total"] == 3

    assert process_mail(public_mail) == {"failed": 0, "sent": 2, "total": 2}
    assert [call.args[0].lower() for call in send.call_args_list] == [KNOWN, UNKNOWN]
    with interest_database.get_connection() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT status, email, public_payload FROM scheduled_emails ORDER BY id"
        )
        assert cur.fetchall() == [
            {"status": "cancelled", "email": "", "public_payload": None},
            {"status": "sent", "email": "", "public_payload": None},
            {"status": "sent", "email": "", "public_payload": None},
        ]


@pytest.mark.integration
@pytest.mark.parametrize(
    ("data_reply", "status"),
    [
        (250, "sent"),
        (None, "failed"),
        (-1, "failed"),
        ("overlong", "failed"),
        ("before-body", "pending"),
        (451, "pending"),
        (550, "pending"),
    ],
)
def test_verein_dispatch_decides_retry_from_data_reply_not_quit(
    public_mail, interest_database, monkeypatch, data_reply, status
):
    import smtplib
    from email import policy
    from email.parser import BytesParser

    monkeypatch.setattr(smtplib.SMTP, "connect", Mock(return_value=(220, b"ready")))
    for method in ("starttls", "login", "ehlo_or_helo_if_needed"):
        monkeypatch.setattr(smtplib.SMTP, method, Mock())
    send = Mock()
    monkeypatch.setattr(smtplib.SMTP, "send", send)
    ready = [(250, b"sender OK"), (250, b"recipient OK"), (354, b"send DATA")]
    replies = ready.copy()
    disconnect = smtplib.SMTPServerDisconnected("connection lost during DATA")
    if data_reply == "before-body":
        replies[-1] = disconnect
    elif data_reply is None:
        replies.append(disconnect)
    elif data_reply == "overlong":
        # smtplib raises this local parser error for a reply line beyond its limit.
        replies.append(smtplib.SMTPResponseException(500, "Line too long."))
    else:
        replies.append((data_reply, b"final DATA reply"))
    if data_reply in (-1, 451, 550):
        replies.append((250, b"reset OK"))
    replies.append((421, b"connection closing"))
    monkeypatch.setattr(smtplib.SMTP, "getreply", Mock(side_effect=replies))

    assert _post(public_mail, "/verein/beitreten", 1, KNOWN).status_code == 202
    assert process_mail(public_mail) == {
        "failed": int(status != "sent"),
        "sent": int(status == "sent"),
        "total": 1,
    }
    with interest_database.get_connection() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT status, email, public_payload, error_message FROM scheduled_emails"
        )
        row = cur.fetchone()
    assert row["status"] == status
    body_writes = [
        call.args[0] for call in send.call_args_list if isinstance(call.args[0], bytes)
    ]
    assert len(body_writes) == int(data_reply != "before-body")
    if status == "failed":
        assert row["error_message"] == "Public mail delivery outcome unknown"
    if status == "pending":
        monkeypatch.setattr(
            smtplib.SMTP,
            "getreply",
            Mock(side_effect=ready + [(250, b"accepted"), (221, b"closed")]),
        )
        assert process_mail(public_mail) == {"failed": 0, "sent": 1, "total": 1}
    else:
        assert row["email"] == "" and row["public_payload"] is None
        parsed = BytesParser(policy=policy.default).parsebytes(body_writes[0])
        link = parsed.get_body().get_content().split("\n\n")[1]
        send.reset_mock()
        assert process_mail(public_mail)["total"] == 0
        send.assert_not_called()
        assert public_mail.get(link).status_code == 200


@pytest.mark.integration
def test_accepted_dispatch_remains_sent_if_intake_expires_it_in_flight(
    public_mail, interest_database, monkeypatch
):
    import email_utils

    route = "/utility/login"
    assert interest_database.save_utility_client("in-flight", "Known", KNOWN)

    def accept(*args, **kwargs):
        with interest_database.get_connection() as conn, conn.cursor() as cur:
            cur.execute("""
                UPDATE scheduled_emails
                SET created_at = CURRENT_TIMESTAMP - INTERVAL '25 hours'
                WHERE public_dispatch_claimed
            """)
        assert _post(public_mail, route, 2, UNKNOWN).status_code == 200
        return email_utils.SendOutcome.ACCEPTED

    monkeypatch.setattr(email_utils, "send_email", accept)
    assert _post(public_mail, route, 1, KNOWN).status_code == 200
    assert process_mail(public_mail) == {"sent": 1, "failed": 0, "total": 1}
    with interest_database.get_connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT status, email FROM scheduled_emails ORDER BY id")
        assert cur.fetchall() == [
            {"status": "sent", "email": ""},
            {"status": "pending", "email": UNKNOWN},
        ]
