# SPDX-License-Identifier: AGPL-3.0-or-later
"""Public mail requests share a confidential recipient budget."""

import hmac
import os
import re
import secrets
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from flask import Flask, has_request_context
from redis import Redis
from redis.exceptions import ConnectionError

from access_token import issue as _issue_access_token
from tests import test_interest_postgres
from tests.security_review_fixtures import make_web

interest_database = test_interest_postgres.interest_database

RECIPIENT = "inbox@example.ch"
OTHER = "other@example.ch"
UNKNOWN = "unknown@example.ch"
REQUEST_ROUTES = (
    "/unsubscribe",
    "/dashboard/access/request",
    "/gemeinde/access/request",
    "/utility/login",
    "/verein/mitglied/zugang",
)
REGISTRATION_ROUTES = (
    "/api/register_anonymous",
    "/api/register_full",
    "/api/register_interest",
    "/utility/register",
    "/verein/beitreten",
)


@pytest.fixture
def mail_app(monkeypatch, request, interest_database):
    import access_token
    import database as db
    import email_utils
    import verein_routes
    from security_extensions import limiter
    from store import interest, token

    monkeypatch.setattr(limiter, "enabled", True)
    monkeypatch.setattr(limiter, "_headers_enabled", True)
    config = {"SITE_RELEASE_ENABLED": True, "CRON_SECRET": "quota-test"}
    if getattr(request, "param", None) == "redis":
        storage_uri = os.environ.get("OPENLEG_TEST_MAIL_REDIS_URL")
        if not storage_uri:
            pytest.skip("requires an isolated OPENLEG_TEST_MAIL_REDIS_URL")
        config.update(
            RATELIMIT_STORAGE_URI=storage_uri, SECRET_KEY=secrets.token_hex(32)
        )
        monkeypatch.setattr(limiter, "_key_prefix", "mail-test-" + secrets.token_hex(8))
    web = make_web(**config)
    send = Mock(return_value=True)

    import app

    interest_database._connection_pool.maxconn = 20
    for module in (app, email_utils):
        monkeypatch.setattr(module, "send_email", send)
    monkeypatch.setattr(email_utils, "EMAIL_ENABLED", True)
    monkeypatch.setattr(verein_routes, "accepting_applications", lambda: True)
    monkeypatch.setattr(
        db,
        "get_building_by_email",
        lambda email, **_kwargs: (
            [] if email == UNKNOWN else [{"building_id": "test-building"}]
        ),
    )
    monkeypatch.setattr(
        db,
        "get_approved_municipality_claims_by_email",
        lambda email, **_kwargs: (
            [] if email == UNKNOWN else [{"id": 1, "admin_email": email}]
        ),
    )
    monkeypatch.setattr(
        db,
        "get_utility_client_by_email",
        lambda email, **_kwargs: (
            {"client_id": "utility-1"} if email.lower() in (RECIPIENT, OTHER) else None
        ),
    )
    monkeypatch.setattr(db, "get_utility_client", Mock(return_value=None))
    monkeypatch.setattr(
        db,
        "request_verein_applicant_access",
        lambda email, *, reserve_mail: (
            {"token": "test-token", "locale": "de_CH"}
            if email != UNKNOWN and reserve_mail(email)
            else None
        ),
    )
    monkeypatch.setattr(access_token, "issue", Mock(return_value="a" * 43))
    monkeypatch.setattr(db, "save_token", Mock(return_value=True))
    monkeypatch.setattr(db, "get_building", Mock(return_value=None))
    monkeypatch.setattr(db, "create_coverage_deletion_tokens", Mock(return_value=[]))
    monkeypatch.setattr(db, "get_deletion_recipient_locale", Mock(return_value=None))

    def save_building(*, on_saved, **kwargs):
        with db.get_connection() as conn, conn.cursor() as cur:
            on_saved(
                cur,
                {
                    "verification_revision": 1,
                    "verification_requested_at": datetime.now(UTC),
                },
            )
        return True

    def save_registration(*, on_saved, **kwargs):
        with db.get_connection() as conn, conn.cursor() as cur:
            on_saved(cur)
        return True

    def issue(*_, reserve_mail):
        return ("test-token", "de_CH") if reserve_mail(RECIPIENT) else None

    monkeypatch.setattr(db, "save_building", Mock(side_effect=save_building))
    monkeypatch.setattr(db, "save_utility_client", Mock(side_effect=save_registration))
    monkeypatch.setattr(
        db, "save_coverage_request", Mock(side_effect=save_registration)
    )
    monkeypatch.setattr(token, "issue_building_verification", Mock(side_effect=issue))
    monkeypatch.setattr(
        interest, "issue_coverage_verification", Mock(side_effect=issue)
    )
    monkeypatch.setattr(
        db,
        "submit_verein_application",
        Mock(
            side_effect=lambda *, email, reserve_mail, **_: (
                "test-token" if reserve_mail(email) else None
            )
        ),
    )
    monkeypatch.setattr(db, "track_event", Mock())
    monkeypatch.setattr(db, "get_referral_code", Mock(return_value=None))
    monkeypatch.setattr(db, "search_municipality_profiles", Mock(return_value=[]))
    monkeypatch.setattr(app, "find_provisional_matches", Mock(return_value=None))
    monkeypatch.setattr(app, "collect_building_locations", Mock(return_value=[]))
    return web, send


def _post(client, route, number, email=RECIPIENT):
    payload = {"email": email}
    if route.startswith("/verein/"):
        with client.session_transaction() as session:
            session["verein_csrf"] = "test-csrf"
        payload.update(
            csrf_token="test-csrf",
            name="Ada Muster",
            adult="yes",
            independent="yes",
            terms="yes",
        )
    elif route in ("/api/register_anonymous", "/api/register_full"):
        payload["profile"] = {"building_id": "test-building", "lat": 47.2, "lon": 8.2}
    elif route == "/api/register_interest":
        payload.update(plz="4533", municipality_name="Riedholz")
    elif route == "/utility/register":
        payload = {"company_name": "Synthetic grid", "contact_email": email}
    encoding = (
        {"json": payload}
        if route.startswith(("/utility/", "/api/"))
        else {"data": payload}
    )
    return client.post(
        route, environ_overrides={"REMOTE_ADDR": f"192.0.2.{number}"}, **encoding
    )


def _process(client):
    response = client.post(
        "/api/cron/process-emails", headers={"X-Cron-Secret": "quota-test"}
    )
    assert response.status_code == 200
    return response.json


def _post_and_process(client, *args):
    response = _post(client, *args)
    _process(client)
    return response


def _response(response):
    body = re.sub(rb'nonce="[^"]+"', b'nonce=""', response.data)
    return (
        response.status_code,
        body,
        response.headers.get("Location"),
        response.headers.get("X-RateLimit-Limit"),
        response.headers.get("X-RateLimit-Remaining"),
    )


@pytest.mark.parametrize("route", REQUEST_ROUTES + REGISTRATION_ROUTES)
def test_recipient_cap_across_client_ips(mail_app, route, caplog, monkeypatch):
    web, send = mail_app
    client = web.test_client()
    if route == "/utility/register":
        # Keep the signup path reachable for repeated successful writes,
        # while a distinct address exercises the existing-client path.
        import database as db

        monkeypatch.setattr(
            db,
            "get_utility_client_by_email",
            lambda email, **_kwargs: (
                {"client_id": "utility-1"} if email == UNKNOWN else None
            ),
        )

    first = _post_and_process(client, route, 1)
    assert first.status_code in (200, 202)
    assert first.headers.get("X-RateLimit-Limit")
    assert _response(_post_and_process(client, route, 2)) == _response(first)
    assert _response(_post_and_process(client, route, 3)) == _response(first)
    assert send.call_count == 3
    capped = _post_and_process(client, route, 4, "  INBOX@EXAMPLE.CH  ")
    assert send.call_count == 3
    assert _response(capped) == _response(first)
    if route in REQUEST_ROUTES or route == "/utility/register":
        assert _response(_post_and_process(client, route, 5, UNKNOWN)) == _response(
            first
        )
        assert send.call_count == 3
    assert "Recipient mail limit reached" in caplog.text
    assert RECIPIENT not in caplog.text.lower()


@pytest.mark.parametrize(
    "route",
    (
        "/dashboard/access/request",
        "/gemeinde/access/request",
        "/unsubscribe",
        "/verein/mitglied/zugang",
    ),
)
@pytest.mark.parametrize(
    ("locale", "message"),
    [
        (
            "de_CH",
            (
                "Falls die Adresse berechtigt ist und wir eine E-Mail senden können, "
                "erhalten Sie einen Link. Falls keine E-Mail ankommt, versuchen Sie es "
                "in einer Stunde erneut."
            ),
        ),
        (
            "en",
            (
                "If this address is eligible and we can send an email, you’ll receive a link. "
                "If no email arrives, try again in an hour."
            ),
        ),
        (
            "fr_CH",
            (
                "Si cette adresse est éligible et que nous pouvons vous envoyer un e-mail, "
                "vous recevrez un lien. Si vous ne recevez aucun e-mail, réessayez dans une heure."
            ),
        ),
        (
            "it_CH",
            (
                "Se questo indirizzo è idoneo e possiamo inviare un’e-mail, riceverà un link. "
                "Se non riceve alcuna e-mail, riprovi tra un’ora."
            ),
        ),
    ],
)
def test_capped_access_and_deletion_acknowledgements_offer_retry(
    mail_app, route, locale, message
):
    web, send = mail_app
    client = web.test_client()
    with client.session_transaction() as session:
        session["locale"] = locale
    for number in range(1, 4):
        uncapped = _post_and_process(client, route, number)
    capped = _post_and_process(client, route, 4)
    unknown = _post_and_process(client, route, 5, UNKNOWN)

    assert send.call_count == 3
    assert capped.status_code == (202 if route.startswith("/verein/") else 200)
    assert _response(capped) == _response(uncapped) == _response(unknown)
    if capped.is_json:
        assert capped.get_json()["message"] == message
    else:
        assert message in capped.text


def _redis_mail_windows(web):
    from limits import RateLimitItemPerDay, RateLimitItemPerHour

    from security_extensions import limiter

    digest = hmac.digest(
        web.secret_key.encode(), f"public-mail-recipient:{RECIPIENT}".encode(), "sha256"
    ).hex()
    storage = limiter.storage
    return [
        (storage.prefixed_key(limit.key_for("public-mail-recipient", digest)), limit)
        for limit in (RateLimitItemPerHour(3), RateLimitItemPerDay(8))
    ]


@pytest.mark.parametrize("mail_app", ["redis"], indirect=True)
def test_new_redis_mail_counters_have_expiry_when_expire_is_denied(
    mail_app, monkeypatch
):
    from security_extensions import RecipientMailAttempt, limiter

    web, _ = mail_app
    storage = limiter.storage
    admin = storage.get_connection()
    username = f"mail-test-{secrets.token_hex(8)}"
    password = secrets.token_hex(32)
    admin.acl_setuser(
        username,
        enabled=True,
        passwords=[f"+{password}"],
        keys=["*"],
        categories=["+@all"],
        commands=["-expire"],
    )
    try:
        with Redis.from_url(
            web.config["RATELIMIT_STORAGE_URI"], username=username, password=password
        ) as restricted:
            monkeypatch.setattr(storage, "get_connection", lambda: restricted)
            with web.test_request_context("/utility/login", method="POST"):
                accepted = RecipientMailAttempt().reserve(RECIPIENT)

        for key, limit in _redis_mail_windows(web):
            assert 0 < admin.ttl(key) <= limit.get_expiry()
            assert admin.get(key) == b"1"
        assert accepted
    finally:
        admin.acl_deluser(username)


@pytest.mark.parametrize("mail_app", ["redis"], indirect=True)
def test_next_reservation_repairs_redis_mail_counters_even_at_the_cap(mail_app):
    from security_extensions import RecipientMailAttempt, limiter

    web, _ = mail_app
    redis = limiter.storage.get_connection()
    windows = _redis_mail_windows(web)
    for key, limit in windows:
        redis.set(key, limit.amount)
        assert redis.ttl(key) == -1

    with web.test_request_context("/utility/login", method="POST"):
        assert not RecipientMailAttempt().reserve(RECIPIENT)
    for key, limit in windows:
        assert 0 < redis.ttl(key) <= limit.get_expiry()
        assert int(redis.get(key)) == limit.amount


@pytest.mark.parametrize("mail_app", ["memory", "redis"], indirect=True)
def test_mail_budget_is_shared_and_private(mail_app):
    from limits import RateLimitItemPerDay, RateLimitItemPerHour

    from security_extensions import _RECIPIENT_MAIL_MEMORY, limiter

    web, send = mail_app
    client = web.test_client()
    for number, route in enumerate(REQUEST_ROUTES[:3], start=1):
        assert _post_and_process(client, route, number).status_code == 200
    assert send.call_count == 3
    assert _post_and_process(client, "/utility/login", 4).status_code == 200
    assert send.call_count == 3
    assert _post_and_process(client, "/utility/login", 5, OTHER).status_code == 200
    assert send.call_count == 4

    digest = hmac.digest(
        web.secret_key.encode(), b"public-mail-recipient:inbox@example.ch", "sha256"
    ).hex()
    storage = limiter.storage
    if web.config["RATELIMIT_STORAGE_URI"] == "memory://":
        counters = _RECIPIENT_MAIL_MEMORY[storage].counters
        keys = [*counters, *storage.storage]
        assert counters.keys().isdisjoint(storage.storage)

        def count(key):
            return counters[key][0]
    else:
        keys = [key.decode() for key in storage.storage.scan_iter()]
        count = storage.get

    for item in (RateLimitItemPerHour(3), RateLimitItemPerDay(8)):
        assert count(item.key_for("public-mail-recipient", digest)) == 3
    assert all(email not in key for email in (RECIPIENT, OTHER) for key in keys)


@pytest.mark.parametrize("route", ["/dashboard/access/request", "/unsubscribe"])
def test_all_links_fit_in_one_delivery(mail_app, route, monkeypatch):
    import access_token
    import database as db

    monkeypatch.setattr(
        db,
        "get_building_by_email",
        lambda _, **_kwargs: [{"building_id": f"profile-{i}"} for i in range(5)],
    )
    access_token.issue.side_effect = [character * 43 for character in "abcde"]
    web, send = mail_app
    assert _post_and_process(web.test_client(), route, 1).status_code == 200
    send.assert_called_once()
    link_path = route.removesuffix("/request")
    assert len(set(re.findall(rf"{link_path}/([\w-]+)", send.call_args.args[2]))) == 5


@pytest.mark.integration
def test_capped_verein_retry_keeps_the_emailed_confirmation(
    mail_app, interest_database, monkeypatch
):
    from store import verein

    monkeypatch.setattr(interest_database, "submit_verein_application", verein.apply)
    web, send = mail_app
    client = web.test_client()
    for number in range(1, 4):
        assert _post_and_process(client, "/verein/beitreten", number).status_code == 202
    token = re.search(r"/verein/bestaetigen/([\w-]+)", send.call_args.args[2])[1]
    assert _post_and_process(client, "/verein/beitreten", 4).status_code == 202
    assert send.call_count == 3
    verein.confirm(token)


@pytest.mark.parametrize("mail_app", ["memory", "redis"], indirect=True)
def test_daily_rejections_leave_the_next_hours_full_quota(mail_app, monkeypatch):
    from limits import RateLimitItemPerDay, RateLimitItemPerHour

    import security_extensions as security

    web, send = mail_app
    client = web.test_client()
    in_memory = web.config["RATELIMIT_STORAGE_URI"] == "memory://"
    clock = Mock(return_value=100.0)
    monkeypatch.setattr(security, "monotonic", clock)
    hour_seconds = RateLimitItemPerHour(3).get_expiry()
    day_seconds = RateLimitItemPerDay(8).get_expiry()
    daily_expiry = clock.return_value + day_seconds
    digest = hmac.digest(
        web.secret_key.encode(), b"public-mail-recipient:inbox@example.ch", "sha256"
    ).hex()
    hourly_key = RateLimitItemPerHour(3).key_for("public-mail-recipient", digest)
    daily_key = RateLimitItemPerDay(8).key_for("public-mail-recipient", digest)

    # Expire each window independently. The final hour starts before the daily
    # window rolls over, so only the daily counter expires after the rejections.
    for hour in range(3):
        for slot in range(3):
            assert (
                _post_and_process(
                    client, "/utility/login", hour * 3 + slot + 1
                ).status_code
                == 200
            )
        if in_memory:
            if hour == 2:
                clock.return_value = daily_expiry - 1
            else:
                clock.return_value += hour_seconds
        else:
            security.limiter.storage.clear(hourly_key)
        assert send.call_count == min((hour + 1) * 3, 8)

    for number in range(10, 13):
        assert _post_and_process(client, "/utility/login", number).status_code == 200
    assert send.call_count == 8
    if in_memory:
        clock.return_value = daily_expiry
    else:
        security.limiter.storage.clear(daily_key)

    for number in range(13, 17):
        assert _post_and_process(client, "/utility/login", number).status_code == 200
        assert send.call_count == min(number - 4, 11)


def test_ip_limit_still_applies_to_distinct_recipients(mail_app):
    web, _ = mail_app
    client = web.test_client()
    for number in range(5):
        assert (
            _post_and_process(
                client, "/unsubscribe", 1, f"other{number}@example.ch"
            ).status_code
            == 200
        )
    assert _post_and_process(client, "/unsubscribe", 1, RECIPIENT).status_code == 429


@pytest.fixture
def reservation_app(monkeypatch):
    from flask_limiter import Limiter
    from flask_limiter.util import get_remote_address

    import security_extensions

    web = Flask(__name__)
    web.config.update(
        SECRET_KEY="synthetic-quota-key", RATELIMIT_STORAGE_URI="memory://"
    )
    monkeypatch.setattr(
        security_extensions, "limiter", Limiter(get_remote_address, app=web)
    )
    return web


def test_recipient_cap_without_request(reservation_app, caplog):
    from security_extensions import RecipientMailAttempt

    with reservation_app.app_context():
        assert not has_request_context()
        for _ in range(3):
            with RecipientMailAttempt() as attempt:
                assert attempt.reserve(RECIPIENT)
                attempt.send(Mock())
        with RecipientMailAttempt() as attempt:
            assert attempt.reserve(RECIPIENT) is False
            assert attempt.capped

    assert "Recipient mail limit reached at <no request>" in caplog.messages


def test_recipient_backend_error_without_request(reservation_app, monkeypatch, caplog):
    import security_extensions as security

    monkeypatch.setattr(
        security,
        "_reserve_mail_windows",
        Mock(side_effect=ConnectionError("storage unavailable")),
    )
    with reservation_app.app_context():
        assert not has_request_context()
        with security.RecipientMailAttempt() as attempt:
            assert attempt.reserve(RECIPIENT) is False
            assert not attempt.capped
        with security.RecipientMailAttempt(purpose="confirmation") as attempt:
            with pytest.raises(
                RuntimeError, match="^Recipient mail limiter unavailable$"
            ):
                attempt.reserve(RECIPIENT)

    assert "Recipient mail limiter unavailable at <no request>" in caplog.messages
    assert "Recipient mail limiter unavailable at confirmation" in caplog.messages


def test_recipient_quota_uses_limiter_fallback(mail_app, monkeypatch, caplog):
    from security_extensions import limiter

    def unavailable(*args, **kwargs):
        raise ConnectionError("storage unavailable")

    monkeypatch.setattr(limiter, "_storage_dead", False)
    monkeypatch.setattr(limiter.storage, "incr", unavailable)
    monkeypatch.setattr(limiter.storage, "check", lambda: False)
    web, send = mail_app
    client = web.test_client()
    for number in range(1, 5):
        assert _post_and_process(client, "/utility/login", number).status_code == 200
    assert send.call_count == 3
    assert "falling back to in-memory storage" in caplog.text


@pytest.mark.parametrize("mail_app", ["redis"], indirect=True)
def test_storage_failure_during_reservation_keeps_success_response(
    mail_app, monkeypatch
):
    from security_extensions import limiter

    web, send = mail_app
    client = web.test_client()
    normal = _post_and_process(client, "/utility/login", 1)
    redis = limiter.storage.get_connection()

    def fail_recipient_reservation(*args, **kwargs):
        raise ConnectionError("storage unavailable")

    monkeypatch.setattr(redis, "eval", fail_recipient_reservation)
    assert _response(_post_and_process(client, "/utility/login", 2)) == _response(
        normal
    )
    send.assert_called_once()


@pytest.mark.parametrize("route", REQUEST_ROUTES)
def test_ineligible_access_leaves_budget_for_eligible_requests(
    mail_app, route, monkeypatch
):
    import database as db

    web, send = mail_app
    client = web.test_client()
    for number in range(1, 4):
        assert _post_and_process(client, route, number, UNKNOWN).status_code in (
            200,
            202,
        )
    send.assert_not_called()

    monkeypatch.setattr(
        db,
        "get_utility_client_by_email",
        lambda _, **_kwargs: {"client_id": "utility-1"},
    )
    for number in range(4, 8):
        assert (
            _post_and_process(client, "/utility/login", number, UNKNOWN).status_code
            == 200
        )
    assert send.call_count == 3


@pytest.mark.parametrize("mail_app", ["memory", "redis"], indirect=True)
def test_parallel_eligible_requests_reserve_at_most_three_deliveries(mail_app):
    web, send = mail_app
    requests = REQUEST_ROUTES * 2
    start = Barrier(len(requests))

    def post(request):
        number, route = request
        with web.test_client() as client:
            start.wait(timeout=10)
            return _post(client, route, number).status_code

    with ThreadPoolExecutor(max_workers=len(requests)) as pool:
        assert (
            list(pool.map(post, enumerate(requests, start=1)))
            == [200, 200, 200, 200, 202] * 2
        )
    assert _process(web.test_client())["total"] == len(REQUEST_ROUTES)
    assert send.call_count == 3


@pytest.mark.integration
@pytest.mark.parametrize(
    ("first", "same", "distinct"),
    [
        ("straße@example.ch", "STRAẞE@example.ch", "strasse@example.ch"),
        ("οσ@example.ch", "ΟΣ@example.ch", "ος@example.ch"),
        ("name@example.ch", "NAME@example.ch", "name+tag@example.ch"),
    ],
)
def test_recipient_quota_uses_postgres_email_identity(
    mail_app, interest_database, monkeypatch, first, same, distinct
):
    from store import utility

    assert utility.save_utility_client("first-client", "First", first)
    assert utility.save_utility_client("distinct-client", "Distinct", distinct)
    monkeypatch.setattr(
        interest_database,
        "get_utility_client_by_email",
        utility.get_utility_client_by_email,
    )
    assert utility.get_utility_client_by_email(same)["client_id"] == "first-client"
    assert (
        utility.get_utility_client_by_email(distinct)["client_id"] == "distinct-client"
    )

    web, send = mail_app
    client = web.test_client()
    for number in range(1, 4):
        assert (
            _post_and_process(client, "/utility/login", number, first).status_code
            == 200
        )
    assert send.call_count == 3
    assert _post_and_process(client, "/utility/login", 4, same).status_code == 200
    assert send.call_count == 3
    assert _post_and_process(client, "/utility/login", 5, distinct).status_code == 200
    assert send.call_count == 4
    assert send.call_args.args[0] == distinct


@pytest.mark.parametrize("route", ["/api/register_anonymous", "/api/register_full"])
def test_building_registration_acknowledges_acceptance_without_claiming_delivery(
    mail_app, route
):
    web, send = mail_app
    client = web.test_client()
    for number in range(1, 5):
        response = _post_and_process(client, route, number)
        assert response.status_code == 200
        payload = response.get_json()
        assert payload["verification_email_sent"] is True
        assert payload["message"] == (
            "Falls wir eine E-Mail an diese Adresse senden können, erhalten Sie einen "
            "Bestätigungslink. Versuchen Sie es später erneut, falls keine E-Mail ankommt."
        )
    assert send.call_count == 3


def test_utility_registration_acknowledges_request_in_json_and_after_form_redirect(
    mail_app, monkeypatch
):
    import database as db

    monkeypatch.setattr(db, "get_utility_client_by_email", lambda _, **_kwargs: None)
    web, send = mail_app
    client = web.test_client()
    message = (
        "Falls ein Konto zu dieser Adresse gehört und wir einen Login-Link senden "
        "können, erhalten Sie eine E-Mail. Fordern Sie den Login-Link später erneut an, "
        "falls keine E-Mail ankommt."
    )
    for number in range(1, 5):
        assert _post_and_process(client, "/utility/register", number).get_json() == {
            "success": True,
            "message": message,
        }
        response = client.post(
            "/utility/register",
            data={"company_name": "Synthetic grid", "contact_email": RECIPIENT},
            environ_overrides={"REMOTE_ADDR": f"192.0.2.{number + 10}"},
            follow_redirects=True,
        )
        _process(client)
        assert response.status_code == 200
        assert message in response.text
    assert send.call_count == 3


@pytest.mark.integration
def test_confirmed_verein_application_does_not_spend_mail_budget(
    mail_app, interest_database, monkeypatch
):
    from store import verein

    monkeypatch.setattr(interest_database, "submit_verein_application", verein.apply)
    token = verein.apply(
        email=RECIPIENT,
        name="Ada Muster",
        affiliation="",
        locale="de_CH",
        privacy_version="test",
    )
    verein.confirm(token)
    web, send = mail_app
    client = web.test_client()
    for number in range(1, 4):
        assert _post_and_process(client, "/verein/beitreten", number).status_code == 202
    send.assert_not_called()
    assert _post_and_process(client, "/utility/login", 4).status_code == 200
    send.assert_called_once()


@pytest.mark.integration
def test_coverage_only_deletion_checks_eligibility_before_reserving(
    mail_app, interest_database, monkeypatch
):
    from store.interest import save_coverage_request
    from store.token import create_coverage_deletion_tokens

    monkeypatch.setattr(
        interest_database,
        "create_coverage_deletion_tokens",
        create_coverage_deletion_tokens,
    )
    web, send = mail_app
    client = web.test_client()
    for number in range(1, 4):
        assert (
            _post_and_process(client, "/unsubscribe", number, UNKNOWN).status_code
            == 200
        )
    send.assert_not_called()
    assert save_coverage_request(
        request_id="coverage-only",
        email=UNKNOWN,
        address="",
        plz="4533",
        municipality_name="Riedholz",
        canton=None,
        bfs_number=None,
        roles=[],
        has_solar=None,
        verification_token="initial",
    )
    for number in range(4, 8):
        assert (
            _post_and_process(client, "/unsubscribe", number, UNKNOWN).status_code
            == 200
        )
    assert send.call_count == 3
    with interest_database.get_connection() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT COUNT(*) AS count FROM tokens WHERE coverage_request_id = 'coverage-only'"
        )
        assert cur.fetchone()["count"] == 3


@pytest.mark.integration
def test_verein_member_access_reserves_the_casefolded_application_identity(
    mail_app, interest_database, monkeypatch
):
    from store import verein

    address = "straße@example.ch"
    canonical_address = "strasse@example.ch"
    monkeypatch.setattr(
        interest_database,
        "request_verein_applicant_access",
        verein.request_applicant_access,
    )
    web, send = mail_app
    client = web.test_client()
    for number in range(1, 4):
        assert (
            _post_and_process(
                client, "/verein/mitglied/zugang", number, address
            ).status_code
            == 202
        )
    send.assert_not_called()

    token = verein.apply(
        email=canonical_address,
        name="Ada Muster",
        affiliation="",
        locale="de_CH",
        privacy_version="test",
    )
    verein.confirm(token)
    for number in range(4, 7):
        assert (
            _post_and_process(
                client, "/verein/mitglied/zugang", number, address
            ).status_code
            == 202
        )
    assert send.call_count == 3
    assert (
        _post_and_process(
            client, "/verein/mitglied/zugang", 7, canonical_address
        ).status_code
        == 202
    )
    assert send.call_count == 3
    with interest_database.get_connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT COUNT(*) AS count FROM verein_applicant_access")
        assert cur.fetchone()["count"] == 3


@pytest.mark.integration
@pytest.mark.parametrize("mail_app", ["redis"], indirect=True)
@pytest.mark.parametrize("route", ["/verein/beitreten", "/verein/mitglied/zugang"])
def test_verein_shares_the_delivery_address_quota_with_utility(
    mail_app, interest_database, monkeypatch, route
):
    from store import utility, verein

    address = "straße@example.ch"
    application_address = "strasse@example.ch"
    assert utility.save_utility_client("utility-1", "Utility", address)
    monkeypatch.setattr(
        interest_database,
        "get_utility_client_by_email",
        utility.get_utility_client_by_email,
    )
    monkeypatch.setattr(interest_database, "submit_verein_application", verein.apply)
    monkeypatch.setattr(
        interest_database,
        "request_verein_applicant_access",
        verein.request_applicant_access,
    )
    if route == "/verein/mitglied/zugang":
        token = verein.apply(
            email=application_address,
            name="Ada Muster",
            affiliation="",
            locale="de_CH",
            privacy_version="test",
        )
        verein.confirm(token)

    web, send = mail_app
    client = web.test_client()
    for number in range(1, 4):
        assert (
            _post_and_process(client, "/utility/login", number, address).status_code
            == 200
        )
    assert [call.args[0] for call in send.call_args_list] == [address] * 3
    assert _post_and_process(client, route, 4, address).status_code == 202
    assert send.call_count == 3

    assert _post_and_process(client, route, 5, application_address).status_code == 202
    assert send.call_count == 4
    assert send.call_args.args[0] == application_address


@pytest.mark.parametrize("route", ["/api/register_interest", "/verein/beitreten"])
def test_confirmation_acknowledgement_offers_retry_even_at_the_cap(mail_app, route):
    web, send = mail_app
    client = web.test_client()
    messages = []
    for number in range(1, 5):
        response = _post_and_process(client, route, number)
        assert response.status_code == 202
        messages.append(response.get_json()["message"])
    assert send.call_count == 3
    message = (
        "Falls wir eine E-Mail an diese Adresse senden können, erhalten Sie einen "
        "Bestätigungslink. Versuchen Sie es später erneut, falls keine E-Mail ankommt."
    )
    assert messages == [message] * 4


@pytest.mark.integration
@pytest.mark.parametrize("route", ["/api/register_anonymous", "/api/register_full"])
def test_invalid_consent_has_the_same_response_for_any_email(interest_database, route):
    assert test_interest_postgres.save_registration(email=RECIPIENT, verified=True)
    web = make_web()
    client = web.test_client()

    responses = [
        client.post(
            route,
            json={
                "email": email,
                "profile": {
                    "building_id": "interest-building",
                    "address": "Testweg 1",
                    "lat": 47.2,
                    "lon": 8.2,
                },
                "consents": {"consent_version": "x" * 17},
            },
        )
        for email in (RECIPIENT, UNKNOWN)
    ]

    assert responses[0].status_code == responses[1].status_code == 400
    assert responses[0].data == responses[1].data
    assert responses[0].json["error"]


@pytest.mark.parametrize("mail_app", ["memory", "redis"], indirect=True)
@pytest.mark.parametrize(
    ("route", "save_name"),
    [
        ("/dashboard/access/request", "save_dashboard_access_token"),
        ("/gemeinde/access/request", "save_municipality_access_token"),
        ("/utility/login", "save_utility_access_token"),
        ("/utility/register", "save_utility_access_token"),
        ("/unsubscribe", "save_token"),
    ],
)
def test_token_write_failure_leaves_quota_for_retry(
    mail_app, monkeypatch, route, save_name
):
    import access_token
    import database as db

    # Use real token creation with an injected failure at persistence.
    monkeypatch.setattr(access_token, "issue", _issue_access_token)
    monkeypatch.setattr(
        db,
        "get_approved_municipality_claims_by_email",
        lambda email, **_kwargs: [{"id": 1, "admin_email": email}],
    )
    if route == "/utility/register":
        from store import utility

        monkeypatch.setattr(
            db, "get_utility_client_by_email", utility.get_utility_client_by_email
        )
        monkeypatch.setattr(db, "save_utility_client", utility.save_utility_client)
    save = Mock(side_effect=[False, False, False, True])
    monkeypatch.setattr(db, save_name, save)

    web, send = mail_app
    client = web.test_client()
    failed = _post(client, route, 1)
    for _ in range(3):
        assert _process(client)["failed"] == 1
    send.assert_not_called()
    retry_route = "/utility/login" if route == "/utility/register" else route
    recovered = _post_and_process(client, retry_route, 4)
    assert recovered.status_code == 200
    assert _response(failed) == _response(recovered)
    assert save.call_count == 4
    send.assert_called_once()


@pytest.mark.parametrize("mail_app", ["memory", "redis"], indirect=True)
@pytest.mark.parametrize("raises", [False, True])
def test_failed_mail_dispatch_still_counts_against_quota(mail_app, raises):
    web, send = mail_app
    send.return_value = False
    if raises:
        send.side_effect = OSError("SMTP unavailable")
    client = web.test_client()
    for number in range(1, 5):
        assert (
            _post_and_process(client, "/dashboard/access/request", number).status_code
            == 200
        )
    assert send.call_count == 3


@pytest.mark.integration
@pytest.mark.parametrize("mail_app", ["memory", "redis"], indirect=True)
@pytest.mark.parametrize(
    ("route", "table", "condition", "status"),
    [
        ("/unsubscribe", "tokens", "FALSE", 200),
        ("/verein/mitglied/zugang", "verein_applicant_access", "FALSE", 202),
        ("/verein/beitreten", "verein_applications", "confirmation_hash IS NULL", 202),
    ],
)
def test_transactional_token_write_failure_leaves_quota_for_retry(
    mail_app, interest_database, monkeypatch, route, table, condition, status
):
    from store import token, verein
    from store.interest import save_coverage_request

    db = interest_database
    email = RECIPIENT
    if route == "/unsubscribe":
        # A coverage-only mailbox reserves from inside the token transaction.
        email = UNKNOWN
        monkeypatch.setattr(
            db, "create_coverage_deletion_tokens", token.create_coverage_deletion_tokens
        )
        assert save_coverage_request(
            request_id="retry-coverage",
            email=email,
            address="",
            plz="4533",
            municipality_name="Riedholz",
            canton=None,
            bfs_number=None,
            roles=[],
            has_solar=None,
            verification_token="initial",
        )
    else:
        monkeypatch.setattr(
            db, "request_verein_applicant_access", verein.request_applicant_access
        )
        monkeypatch.setattr(db, "submit_verein_application", verein.apply)
        if route == "/verein/mitglied/zugang":
            verein.confirm(
                verein.apply(
                    email=email,
                    name="Ada Muster",
                    affiliation="",
                    locale="de_CH",
                    privacy_version="test",
                )
            )

    with db.get_connection() as conn, conn.cursor() as cur:
        cur.execute(
            f"ALTER TABLE {table} ADD CONSTRAINT token_write_failure "
            f"CHECK ({condition}) NOT VALID"
        )

    web, send = mail_app
    client = web.test_client()
    assert _post(client, route, 1, email).status_code == status
    for _ in range(3):
        assert _process(client)["failed"] == 1
    send.assert_not_called()

    with db.get_connection() as conn, conn.cursor() as cur:
        cur.execute(f"ALTER TABLE {table} DROP CONSTRAINT token_write_failure")
    assert _post_and_process(client, route, 4, email).status_code == (
        200 if route == "/unsubscribe" else 202
    )
    send.assert_called_once()


@pytest.mark.parametrize(
    ("route", "store_module", "issue_name", "status"),
    [
        ("/api/register_anonymous", "token", "issue_building_verification", 200),
        ("/api/register_full", "token", "issue_building_verification", 200),
        ("/api/register_interest", "interest", "issue_coverage_verification", 202),
    ],
)
def test_registration_token_write_failure_spends_no_quota(
    mail_app, monkeypatch, route, store_module, issue_name, status
):
    from store import interest, token

    store = {"interest": interest, "token": token}[store_module]

    def fail(*_, reserve_mail):
        assert reserve_mail(RECIPIENT)
        raise ValueError("token persistence unavailable")

    web, send = mail_app
    client = web.test_client()
    with monkeypatch.context() as patch:
        patch.setattr(store, issue_name, fail)
        response = _post(client, route, 1)
        assert response.status_code == status
        for _ in range(3):
            assert _process(client)["failed"] == 1
    send.assert_not_called()
    recovered = _post_and_process(client, route, 4)
    assert _response(recovered) == _response(response)
    send.assert_called_once()


@pytest.mark.parametrize(
    "route", ["/api/register_anonymous", "/api/register_full", "/api/register_interest"]
)
def test_registration_worker_releases_quota_on_mail_preparation_failure(
    mail_app, monkeypatch, route
):
    import public_mail

    web, send = mail_app
    client = web.test_client()
    with monkeypatch.context() as patch:
        patch.setattr(
            public_mail, "gettext", Mock(side_effect=ValueError("mail preparation"))
        )
        accepted = _post(client, route, 1)
        for _ in range(3):
            assert _process(client)["failed"] == 1
        send.assert_not_called()
    assert _response(_post_and_process(client, route, 4)) == _response(accepted)
    send.assert_called_once()


def test_registration_spends_no_quota_on_enqueue_failure(mail_app, monkeypatch):
    from store import email_queue

    web, send = mail_app
    client = web.test_client()
    route = "/api/register_anonymous"
    with monkeypatch.context() as patch:
        patch.setattr(
            email_queue,
            "schedule_public_email",
            Mock(side_effect=RuntimeError("queue unavailable")),
        )
        for number in range(1, 4):
            assert _post(client, route, number).status_code == 503
    send.assert_not_called()
    assert _post_and_process(client, route, 4).status_code == 200
    send.assert_called_once()


@pytest.mark.parametrize("mail_app", ["memory", "redis"], indirect=True)
def test_release_only_decrements_original_windows_and_preserves_expiry(
    mail_app, monkeypatch
):
    from limits import RateLimitItemPerDay, RateLimitItemPerHour

    import security_extensions as security
    from security_extensions import RecipientMailAttempt

    web, _ = mail_app
    storage = security.limiter.storage
    clock = Mock(return_value=100.0)
    monkeypatch.setattr(security, "monotonic", clock)
    digest = hmac.digest(
        web.secret_key.encode(), f"public-mail-recipient:{RECIPIENT}".encode(), "sha256"
    ).hex()
    hourly, daily = [
        limit.key_for("public-mail-recipient", digest)
        for limit in (RateLimitItemPerHour(3), RateLimitItemPerDay(8))
    ]
    redis = (
        storage.get_connection()
        if web.config["RATELIMIT_STORAGE_URI"] != "memory://"
        else None
    )

    def expiry(key):
        if redis:
            return redis.pexpiretime(storage.prefixed_key(key))
        return security._RECIPIENT_MAIL_MEMORY[storage].counters[key][1]

    def count(key):
        if redis:
            return storage.get(key)
        return security._RECIPIENT_MAIL_MEMORY[storage].counters[key][0]

    with web.test_request_context("/utility/login", method="POST"):
        with RecipientMailAttempt() as prior:
            assert prior.reserve(RECIPIENT)
            daily_expiry = expiry(daily)
            # Start a new hour while the first request is still in flight.
            if redis:
                redis.pexpire(storage.prefixed_key(hourly), 1)
                time.sleep(0.005)
            else:
                clock.return_value = expiry(hourly)
            current = RecipientMailAttempt()
            assert current.reserve(RECIPIENT)
            current.send(Mock())
            hourly_expiry = expiry(hourly)

        assert count(hourly) == count(daily) == 1
        assert expiry(hourly) == hourly_expiry
        assert expiry(daily) == daily_expiry

        # A release back to zero keeps the current window for its next use.
        if redis:
            storage.clear(hourly)
        else:
            clock.return_value = expiry(hourly)
        with RecipientMailAttempt() as retry:
            assert retry.reserve(RECIPIENT)
            hourly_expiry = expiry(hourly)
        assert count(hourly) == 0
        assert expiry(hourly) == hourly_expiry
        with RecipientMailAttempt() as retry:
            assert retry.reserve(RECIPIENT)
            assert expiry(hourly) == hourly_expiry


def test_limiter_expiry_sweep_cannot_discard_a_renewed_mail_window(monkeypatch):
    from limits import RateLimitItemPerHour
    from limits.storage import memory

    import security_extensions as security

    storage = memory.MemoryStorage()
    storage.timer.join()
    monkeypatch.setattr(storage, "_MemoryStorage__schedule_expiry", lambda: None)
    clock = Mock(return_value=100.0)
    monkeypatch.setattr(memory, "time", SimpleNamespace(time=clock))
    monkeypatch.setattr(security, "monotonic", clock, raising=False)
    limit = RateLimitItemPerHour(1)
    windows = [("recipient", limit)]
    assert security._reserve_mail_windows(storage, windows)
    storage.incr("ip", limit.get_expiry())
    clock.return_value += limit.get_expiry()

    def renew_during_sweep():
        # The sweep already read an expired timestamp. Let a reservation roll
        # the mail window over before the sweep acts on that timestamp.
        clock.side_effect = None
        assert security._reserve_mail_windows(storage, windows)
        return clock.return_value

    clock.side_effect = renew_during_sweep
    storage._MemoryStorage__expire_events()
    assert clock.side_effect is None
    assert security._reserve_mail_windows(storage, windows) == []


def test_memory_mail_windows_bound_capacity_and_cleanup(monkeypatch):
    from limits import RateLimitItemPerDay, RateLimitItemPerHour
    from limits.storage import MemoryStorage

    import security_extensions as security

    storage = MemoryStorage()
    clock = Mock(return_value=100.0)
    monkeypatch.setattr(security, "monotonic", clock)
    monkeypatch.setattr(security, "_RECIPIENT_MAIL_MAX_WINDOWS", 1024)
    hourly, daily = RateLimitItemPerHour(3), RateLimitItemPerDay(8)

    def reserve(recipient):
        return security._reserve_mail_windows(
            storage, [(f"{recipient}:hour", hourly), (f"{recipient}:day", daily)]
        )

    for recipient in range(512):
        assert reserve(recipient)
    memory = security._RECIPIENT_MAIL_MEMORY[storage]
    for recipient in range(512, 1024):
        assert not reserve(recipient)
    assert len(memory.counters) == len(memory.expirations) == 1024

    # Existing reservations can still spend and return quota at capacity.
    held = reserve(0)
    assert held
    assert reserve(0)
    assert not reserve(0)
    security._release_mail_windows(storage, held)
    assert reserve(0)
    assert not reserve(0)

    clock.return_value += daily.get_expiry()
    assert reserve(1024)
    assert len(memory.counters) == 1024 - security._RECIPIENT_MAIL_CLEANUP_BATCH + 2
    # Renew while the old daily expiry is still queued for cleanup.
    for _ in range(3):
        assert reserve(0)
    for _ in range(16):
        assert not reserve(0)
    assert set(memory.counters) == {"1024:hour", "1024:day", "0:hour", "0:day"}
    assert len(memory.expirations) == 4
