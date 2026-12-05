# SPDX-License-Identifier: AGPL-3.0-or-later
"""Route contracts for private dashboard sessions and LEG mutations."""

from pathlib import Path
from unittest.mock import MagicMock

import pytest

import access_token
import email_utils
from tests.mail_queue_helpers import fake_queue, process_mail
from tests.test_app_organic_routes import _disable_rate_limit_hooks


@pytest.fixture
def app_module():
    import app as imported_app

    web = imported_app.create_app(
        {
            "TESTING": True,
            "SECRET_KEY": "dashboard-access-test-key",
            "APP_BASE_URL": "http://localhost:5003",
            "RATELIMIT_STORAGE_URI": "memory://",
        },
        load_environment=False,
        check_database=False,
    )
    hooks = _disable_rate_limit_hooks(web)
    try:
        imported_app.web = web
        yield imported_app
    finally:
        web.before_request_funcs[None] = hooks


def _set_session(client, building_id="building-session", csrf_token="csrf-secret"):
    with client.session_transaction() as state:
        state["dashboard_building_id"] = building_id
        state["dashboard_csrf_token"] = csrf_token


def _readiness(building_id, **_kwargs):
    return {
        "error": None,
        "user": {
            "building_id": building_id,
            "address": "Musterweg 1",
            "annual_consumption_kwh": None,
            "potential_pv_kwp": None,
        },
        "readiness_score": 25,
        "checks": [],
        "neighbor_count": 0,
        "referral_link": "",
    }


def test_magic_link_is_exchanged_once_for_clean_session_url(app_module, monkeypatch):
    raw_token = "a" * 43
    consumed_hashes = []

    def consume(token_hash):
        consumed_hashes.append(token_hash)
        return (
            {"building_id": "building-session"} if len(consumed_hashes) == 1 else None
        )

    monkeypatch.setattr(app_module.db, "consume_dashboard_access_token", consume)
    client = app_module.web.test_client()

    with client.session_transaction() as state:
        state["stale_session_value"] = "must-be-rotated-away"

    response = client.get(f"/dashboard/access/{raw_token}")

    assert response.status_code == 302
    assert response.headers["Location"].endswith("/dashboard")
    assert raw_token not in response.headers["Location"]
    assert "bid=" not in response.headers["Location"]
    assert response.headers["Referrer-Policy"] == "no-referrer"
    assert "no-store" in response.headers["Cache-Control"]
    assert raw_token not in consumed_hashes
    with client.session_transaction() as state:
        assert state["dashboard_building_id"] == "building-session"
        assert state["dashboard_csrf_token"]
        assert state.permanent is True
        assert "stale_session_value" not in state

    replay_client = app_module.web.test_client()
    replay = replay_client.get(f"/dashboard/access/{raw_token}")
    assert replay.status_code == 302
    assert replay.headers["Location"].endswith("/dashboard?access=invalid")
    with replay_client.session_transaction() as state:
        assert "dashboard_building_id" not in state
    landing = replay_client.get(replay.headers["Location"])
    assert 'action="/dashboard/access/request"' in landing.get_data(as_text=True)


def test_session_identity_wins_over_legacy_bid(app_module, monkeypatch):
    seen = []
    monkeypatch.setattr(
        app_module.dashboard_module,
        "readiness",
        lambda building_id, **kwargs: (
            seen.append(building_id) or _readiness(building_id, **kwargs)
        ),
    )
    client = app_module.web.test_client()
    _set_session(client)

    response = client.get("/dashboard?bid=building-attacker")

    assert response.status_code == 200
    assert seen == ["building-session"]
    html = response.get_data(as_text=True)
    assert "Nur Lesezugriff" not in html
    assert 'action="/dashboard/logout"' in html
    assert 'name="csrf_token" value="csrf-secret"' in html


def test_legacy_bid_is_ignored_and_requires_secure_access(app_module, monkeypatch):
    readiness = MagicMock(side_effect=_readiness)
    monkeypatch.setattr(app_module.dashboard_module, "readiness", readiness)
    client = app_module.web.test_client()

    response = client.get("/dashboard?bid=building-legacy")

    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert 'action="/dashboard/access/request"' in html
    assert "Musterweg 1" not in html
    readiness.assert_not_called()


def test_dashboard_without_identity_offers_access_request(app_module):
    client = app_module.web.test_client()

    response = client.get("/dashboard")

    assert response.status_code == 200
    assert 'action="/dashboard/access/request"' in response.get_data(as_text=True)


def test_access_request_has_same_public_response_for_known_and_unknown_email(
    app_module, monkeypatch
):
    client = app_module.web.test_client()
    fake_queue(monkeypatch)
    send = MagicMock(return_value=True)
    monkeypatch.setattr(email_utils, "send_email", send)
    monkeypatch.setattr(
        access_token,
        "issue",
        lambda _kind, _db, _building_id, **_kwargs: "a" * 43,
    )

    monkeypatch.setattr(
        app_module.db, "get_building_by_email", lambda _email, **_kwargs: []
    )
    unknown = client.post(
        "/dashboard/access/request", data={"email": "unknown@example.ch"}
    )

    monkeypatch.setattr(
        app_module.db,
        "get_building_by_email",
        lambda email, **_kwargs: (
            [{"building_id": "building-known"}] if email == "known@example.ch" else []
        ),
    )
    known = client.post("/dashboard/access/request", data={"email": "known@example.ch"})

    assert unknown.status_code == known.status_code == 200
    generic_message = (
        "Falls die Adresse berechtigt ist und wir eine E-Mail senden können"
    )
    assert generic_message in unknown.get_data(as_text=True)
    assert generic_message in known.get_data(as_text=True)
    send.assert_not_called()
    process_mail(client)
    send.assert_called_once()
    body = send.call_args.args[2]
    assert "/dashboard/access/" in body
    assert "bid=" not in body
    assert "building-known" not in body


def test_access_request_stays_generic_when_mail_delivery_raises(
    app_module, monkeypatch
):
    client = app_module.web.test_client()
    monkeypatch.setattr(
        app_module.db,
        "get_building_by_email",
        lambda email, **_kwargs: (
            [{"building_id": "building-known"}] if email == "known@example.ch" else []
        ),
    )
    monkeypatch.setattr(
        access_token,
        "issue",
        lambda _kind, _db, _building_id, **_kwargs: "a" * 43,
    )
    fake_queue(monkeypatch)
    monkeypatch.setattr(
        email_utils,
        "send_email",
        MagicMock(side_effect=RuntimeError("mail transport unavailable")),
    )

    response = client.post(
        "/dashboard/access/request", data={"email": "known@example.ch"}
    )

    assert response.status_code == 200
    assert process_mail(client)["failed"] == 1
    assert (
        "Falls die Adresse berechtigt ist und wir eine E-Mail senden können"
        in response.get_data(as_text=True)
    )


def test_leg_mutation_requires_session_and_csrf(app_module, monkeypatch):
    invite = MagicMock(return_value={"error": None})
    monkeypatch.setattr(app_module.dashboard_module, "leg_invite_by_email", invite)
    client = app_module.web.test_client()

    anonymous = client.post(
        "/leg/community/community-1/invite",
        data={"bid": "building-attacker", "invite_email": "new@example.ch"},
    )
    assert anonymous.status_code == 401

    _set_session(client)
    missing_csrf = client.post(
        "/leg/community/community-1/invite",
        data={"bid": "building-attacker", "invite_email": "new@example.ch"},
    )
    assert missing_csrf.status_code == 400
    invite.assert_not_called()

    accepted = client.post(
        "/leg/community/community-1/invite",
        data={
            "bid": "building-attacker",
            "invite_email": "new@example.ch",
            "csrf_token": "csrf-secret",
        },
    )
    assert accepted.status_code == 302
    invite.assert_called_once_with("community-1", "building-session", "new@example.ch")
    assert "bid=" not in accepted.headers["Location"]


def test_leg_mutation_rejects_non_ascii_csrf_as_bad_request(app_module, monkeypatch):
    invite = MagicMock(return_value={"error": None})
    monkeypatch.setattr(app_module.dashboard_module, "leg_invite_by_email", invite)
    client = app_module.web.test_client()
    _set_session(client)

    response = client.post(
        "/leg/community/community-1/invite",
        data={"csrf_token": "nön-ascii", "invite_email": "new@example.ch"},
    )

    assert response.status_code == 400
    invite.assert_not_called()


def test_vnb_formation_submission_uses_session_identity_and_csrf(
    app_module, monkeypatch
):
    submit = MagicMock(return_value={"error": None, "state": "prepared"})
    monkeypatch.setattr(app_module.dashboard_module, "leg_submit_vnb_formation", submit)
    client = app_module.web.test_client()

    anonymous = client.post(
        "/leg/community/community-1/vnb-submissions",
        data={"csrf_token": "csrf-secret", "bid": "building-attacker"},
    )
    assert anonymous.status_code == 401

    _set_session(client)
    missing_csrf = client.post("/leg/community/community-1/vnb-submissions")
    assert missing_csrf.status_code == 400

    accepted = client.post(
        "/leg/community/community-1/vnb-submissions",
        data={"csrf_token": "csrf-secret", "bid": "building-attacker"},
    )
    assert accepted.status_code == 302
    submit.assert_called_once_with("community-1", "building-session")
    assert "bid=" not in accepted.headers["Location"]


def test_vnb_manual_handover_is_private_and_community_scoped(app_module, monkeypatch):
    package = MagicMock(return_value={"manual_package": b"zip"})
    monkeypatch.setattr(app_module.dashboard_module, "leg_vnb_manual_package", package)
    client = app_module.web.test_client()

    anonymous = client.get("/leg/community/community-1/vnb-submissions/case-1/handover")
    assert anonymous.status_code == 401
    package.assert_not_called()

    _set_session(client)
    response = client.get("/leg/community/community-1/vnb-submissions/case-1/handover")
    assert response.status_code == 200
    assert response.data == b"zip"
    assert "attachment" in response.headers["Content-Disposition"]
    assert "no-store" in response.headers["Cache-Control"]
    package.assert_called_once_with("community-1", "case-1", "building-session")


def test_vnb_manual_delivery_confirmation_requires_csrf(app_module, monkeypatch):
    mark = MagicMock(return_value={"error": None, "state": "delivered"})
    monkeypatch.setattr(
        app_module.dashboard_module, "leg_mark_vnb_manual_delivered", mark
    )
    client = app_module.web.test_client()
    _set_session(client)

    missing = client.post("/leg/community/community-1/vnb-submissions/case-1/delivered")
    assert missing.status_code == 400
    mark.assert_not_called()

    accepted = client.post(
        "/leg/community/community-1/vnb-submissions/case-1/delivered",
        data={"csrf_token": "csrf-secret"},
    )
    assert accepted.status_code == 302
    mark.assert_called_once_with("community-1", "case-1", "building-session")


def test_vnb_manual_delivery_preserves_authorization_status(app_module, monkeypatch):
    monkeypatch.setattr(
        app_module.dashboard_module,
        "leg_mark_vnb_manual_delivered",
        MagicMock(return_value={"error": "Keine Berechtigung.", "error_status": 403}),
    )
    client = app_module.web.test_client()
    _set_session(client)

    response = client.post(
        "/leg/community/community-1/vnb-submissions/case-1/delivered",
        data={"csrf_token": "csrf-secret"},
    )

    assert response.status_code == 403


def test_vnb_mutation_delivery_preserves_authorization_status(app_module, monkeypatch):
    monkeypatch.setattr(
        app_module.dashboard_module,
        "leg_mark_vnb_mutation_delivered",
        MagicMock(return_value={"error": "Keine Berechtigung.", "error_status": 403}),
    )
    client = app_module.web.test_client()
    _set_session(client)

    response = client.post(
        "/leg/community/community-1/vnb-mutations/case-1/delivered",
        data={"csrf_token": "csrf-secret"},
    )

    assert response.status_code == 403


def test_vnb_membership_mutation_uses_session_identity_and_csrf(
    app_module, monkeypatch
):
    submit = MagicMock(return_value={"error": None, "state": "prepared"})
    monkeypatch.setattr(app_module.dashboard_module, "leg_submit_vnb_mutation", submit)
    client = app_module.web.test_client()
    _set_session(client)

    response = client.post(
        "/leg/community/community-1/vnb-mutations",
        data={
            "csrf_token": "csrf-secret",
            "mutation_id": "mutation-1",
            "participant_id": "building-2",
            "mutation_type": "exit",
            "effective_date": "2026-10-01",
            "source_agreement_id": "agreement-v3",
            "bid": "building-attacker",
        },
    )

    assert response.status_code == 302
    submit.assert_called_once_with(
        "community-1",
        "building-session",
        "mutation-1",
        "building-2",
        "exit",
        "2026-10-01",
        "agreement-v3",
        {},
    )


def test_leg_document_uses_session_identity_not_query_bid(app_module, monkeypatch):
    document_for_member = MagicMock(
        return_value={"pdf_data": b"pdf", "filename": "vertrag.pdf"}
    )
    monkeypatch.setattr(
        app_module.dashboard_module, "leg_document_for_member", document_for_member
    )
    client = app_module.web.test_client()

    anonymous = client.get("/leg/document/7?bid=building-attacker")
    assert anonymous.status_code == 404
    document_for_member.assert_not_called()

    _set_session(client)
    authenticated = client.get("/leg/document/7?bid=building-attacker")
    assert authenticated.status_code == 200
    document_for_member.assert_called_once_with(7, "building-session")


def test_leg_document_quotes_untrusted_filename_safely(app_module, monkeypatch):
    monkeypatch.setattr(
        app_module.dashboard_module,
        "leg_document_for_member",
        lambda _doc_id, _building_id: {
            "pdf_data": b"pdf",
            "filename": 'Gründung "final"; v1.pdf',
        },
    )
    client = app_module.web.test_client()
    _set_session(client)

    response = client.get("/leg/document/7")

    assert response.status_code == 200
    disposition = response.headers["Content-Disposition"]
    assert disposition.startswith("inline;")
    assert 'filename="Grundung \\"final\\"; v1.pdf"' in disposition
    assert "filename*=UTF-8''Gr%C3%BCndung%20%22final%22%3B%20v1.pdf" in disposition


def test_logout_requires_csrf_revokes_links_and_clears_session(app_module, monkeypatch):
    revoke = MagicMock(return_value=2)
    monkeypatch.setattr(app_module.db, "revoke_dashboard_access_tokens", revoke)
    client = app_module.web.test_client()
    _set_session(client)

    rejected = client.post("/dashboard/logout")
    assert rejected.status_code == 400

    response = client.post("/dashboard/logout", data={"csrf_token": "csrf-secret"})

    assert response.status_code == 302
    assert response.headers["Location"].endswith("/dashboard")
    revoke.assert_called_once_with("building-session")
    with client.session_transaction() as state:
        assert "dashboard_building_id" not in state
        assert "dashboard_csrf_token" not in state


def test_http_access_exchange_emits_session_cookie_without_secure_attribute(
    monkeypatch,
):
    import app as app_module

    raw_token = "a" * 43
    monkeypatch.setattr(
        app_module.db,
        "consume_dashboard_access_token",
        lambda _token_hash: {"building_id": "building-session"},
    )
    web = app_module.create_app(
        {
            "TESTING": True,
            "SECRET_KEY": "dashboard-access-test-key",
            "APP_BASE_URL": "http://localhost:5003",
            "SESSION_COOKIE_SECURE": False,
            "RATELIMIT_STORAGE_URI": "memory://",
        },
        load_environment=False,
        check_database=False,
    )
    hooks = _disable_rate_limit_hooks(web)
    try:
        client = web.test_client()
        response = client.get(f"/dashboard/access/{raw_token}", follow_redirects=False)
    finally:
        web.before_request_funcs[None] = hooks

    assert response.status_code == 302
    set_cookies = response.headers.getlist("Set-Cookie")
    session_cookie = next((c for c in set_cookies if c.startswith("session=")), None)
    assert session_cookie is not None
    assert "Secure" not in session_cookie


def test_https_base_url_defaults_session_cookie_to_secure(monkeypatch):
    import app as app_module

    monkeypatch.delenv("SESSION_COOKIE_SECURE", raising=False)
    monkeypatch.setenv("APP_BASE_URL", "https://openleg.ch")
    web = app_module.create_app(
        {"TESTING": True, "RATELIMIT_STORAGE_URI": "memory://"},
        load_environment=False,
        check_database=False,
    )

    assert web.config["SESSION_COOKIE_SECURE"] is True


@pytest.mark.parametrize("value", ["true", "TRUE", "1", "yes", "on"])
def test_session_cookie_secure_accepts_truthy_environment_values(monkeypatch, value):
    import app as app_module

    monkeypatch.setenv("SESSION_COOKIE_SECURE", value)
    web = app_module.create_app(
        {"TESTING": True, "RATELIMIT_STORAGE_URI": "memory://"},
        load_environment=False,
        check_database=False,
    )

    assert web.config["SESSION_COOKIE_SECURE"] is True


@pytest.mark.parametrize(
    ("value", "expected"),
    [("invalid", 900), ("1", 60), ("999999", 86_400)],
)
def test_dashboard_token_ttl_is_validated_and_clamped(monkeypatch, value, expected):
    import app as app_module

    monkeypatch.setenv("DASHBOARD_ACCESS_TOKEN_TTL_SECONDS", value)
    web = app_module.create_app(
        {"TESTING": True, "RATELIMIT_STORAGE_URI": "memory://"},
        load_environment=False,
        check_database=False,
    )

    assert web.config["DASHBOARD_ACCESS_TOKEN_TTL_SECONDS"] == expected


def test_private_dashboard_and_document_responses_are_never_cached(
    app_module, monkeypatch
):
    monkeypatch.setattr(app_module.dashboard_module, "readiness", _readiness)
    monkeypatch.setattr(
        app_module.dashboard_module,
        "leg_document_for_member",
        lambda _doc_id, _building_id: {
            "pdf_data": b"pdf",
            "filename": "vertrag.pdf",
        },
    )
    client = app_module.web.test_client()
    _set_session(client)

    for path in ("/dashboard", "/leg/document/7"):
        response = client.get(path)
        assert "no-store" in response.headers["Cache-Control"]
        assert response.headers["Referrer-Policy"] == "no-referrer"


def test_legacy_leg_view_does_not_offer_private_document_download(
    app_module, monkeypatch
):
    overview = {
        "error": None,
        "community": {
            "community_id": "community-1",
            "name": "LEG Musterweg",
            "status": "interested",
            "distribution_model": "simple",
            "readiness_score": 25,
            "member_count": {"confirmed": 1, "total": 1, "invited": 0},
            "members": [
                {
                    "building_id": "building-legacy",
                    "role": "admin",
                    "status": "confirmed",
                    "address": "Musterweg 1",
                }
            ],
            "next_steps": [],
        },
        "viewer_building_id": "building-legacy",
        "is_admin": True,
        "leg_documents": [
            {"id": 7, "filename": "vertrag.pdf", "signing_status": "draft"}
        ],
        "correspondence": [],
    }
    seen = []

    def leg_overview(community_id, building_id):
        seen.append((community_id, building_id))
        if not building_id:
            return {"error": "Sicherer Zugang erforderlich", "community": None}
        return overview

    monkeypatch.setattr(app_module.dashboard_module, "leg_overview", leg_overview)
    client = app_module.web.test_client()

    anonymous = client.get("/leg/dashboard?cid=community-1&bid=building-legacy")
    assert "LEG Musterweg" not in anonymous.get_data(as_text=True)
    assert "/leg/document/7" not in anonymous.get_data(as_text=True)
    assert seen == [("community-1", "")]

    _set_session(client, building_id="building-legacy")
    authenticated = client.get("/leg/dashboard?cid=community-1")
    assert "/leg/document/7" in authenticated.get_data(as_text=True)
    assert seen[-1] == ("community-1", "building-legacy")


def _correspondence_overview():
    return {
        "error": None,
        "community": {
            "community_id": "community-1",
            "name": "LEG Musterweg",
            "status": "interested",
            "distribution_model": "simple",
            "readiness_score": 25,
            "member_count": {"confirmed": 1, "total": 1, "invited": 0},
            "members": [
                {
                    "building_id": "building-session",
                    "role": "admin",
                    "status": "confirmed",
                    "address": "Musterweg 1",
                }
            ],
            "next_steps": [],
        },
        "viewer_building_id": "building-session",
        "is_admin": True,
        "leg_documents": [],
        "correspondence": [],
    }


def test_correspondence_post_success_is_private_and_redirects(app_module, monkeypatch):
    log = MagicMock(return_value=5)
    monkeypatch.setattr(app_module.db, "log_correspondence", log)
    monkeypatch.setattr(
        app_module.dashboard_module.formation_wizard,
        "get_community_status",
        lambda _cid, _bid: _correspondence_overview()["community"],
    )
    client = app_module.web.test_client()
    _set_session(client)

    response = client.post(
        "/leg/community/community-1/correspondence",
        data={
            "csrf_token": "csrf-secret",
            "direction": "out",
            "channel": "email",
            "counterparty": "VNB",
            "subject": "Netzanschluss",
            "notes": "Anfrage gesendet",
        },
    )

    log.assert_called_once()
    assert log.call_args.kwargs["direction"] == "out"
    assert log.call_args.kwargs["community_id"] == "community-1"
    assert log.call_args.kwargs["logged_by"] == "building-session"
    assert response.status_code == 302
    assert response.headers["Location"].endswith(
        "/leg/community/community-1/correspondence"
    )
    assert "bid=" not in response.headers["Location"]
    assert "no-store" in response.headers["Cache-Control"]
    assert response.headers["Referrer-Policy"] == "no-referrer"


def test_correspondence_post_validation_failure_is_private(app_module, monkeypatch):
    log = MagicMock(
        return_value={"error": "Eintrag ungültig (Richtung oder Kanal unbekannt)."}
    )
    monkeypatch.setattr(app_module.dashboard_module, "leg_log_correspondence", log)
    monkeypatch.setattr(
        app_module.dashboard_module,
        "leg_overview",
        MagicMock(
            side_effect=lambda community_id, building_id, **_kwargs: (
                _correspondence_overview()
            )
        ),
    )
    client = app_module.web.test_client()
    _set_session(client)

    response = client.post(
        "/leg/community/community-1/correspondence",
        data={"csrf_token": "csrf-secret", "direction": "", "channel": ""},
    )

    assert response.status_code == 400
    assert "no-store" in response.headers["Cache-Control"]
    assert response.headers["Referrer-Policy"] == "no-referrer"
    assert "Eintrag ungültig" in response.get_data(as_text=True)
    assert log.call_args.args[:2] == ("community-1", "building-session")


def test_public_dashboard_response_stays_public_without_session(app_module):
    client = app_module.web.test_client()

    response = client.get("/dashboard")

    assert response.status_code == 200
    assert "no-store" not in response.headers.get("Cache-Control", "")
    assert response.headers.get("Referrer-Policy") != "no-referrer"


def test_public_dashboard_response_stays_public_with_blank_session(app_module):
    client = app_module.web.test_client()
    with client.session_transaction() as flask_session:
        flask_session["dashboard_building_id"] = "   "

    response = client.get("/dashboard")

    assert response.status_code == 200
    assert "no-store" not in response.headers.get("Cache-Control", "")
    assert response.headers.get("Referrer-Policy") != "no-referrer"


def test_leg_forms_use_csrf_and_never_submit_building_id(app_module, monkeypatch):
    templates = [
        Path("templates/leg_dashboard.html"),
        *Path("templates/leg_workspace").glob("*.html"),
    ]
    source = "\n".join(path.read_text(encoding="utf-8") for path in templates)

    assert 'name="bid"' not in source
    assert source.count('name="csrf_token"') >= 5
    assert "?bid=" not in source

    overview = _correspondence_overview()
    overview["community"]["status"] = "signatures_pending"
    overview["vnb_retry_case_id"] = "c0"
    overview["vnb_submissions"] = [
        {"state": "failed", "next_action": "retry", "retryable": True, "case_id": "c0"},
        {"state": "failed", "next_action": "review_rejection"},
        {"state": "rejected", "next_action": "retry"},
        {"state": "failed", "next_action": "escalate"},
        {"state": "prepared", "next_action": "download_package", "case_id": "case-1"},
    ]
    monkeypatch.setattr(
        app_module.dashboard_module,
        "leg_overview",
        MagicMock(side_effect=lambda community_id, building_id: overview),
    )
    client = app_module.web.test_client()
    _set_session(client)

    response = client.get("/leg/dashboard?cid=community-1")
    html = response.get_data(as_text=True)

    assert "Nächster Schritt: Ablehnung prüfen" in html
    assert "Nächster Schritt: Einleitung erneut möglich" in html
    # Only the newest retryable failure says a retry is possible (#959).
    assert html.count("Nächster Schritt: Einleitung erneut möglich") == 1
    assert "Nächster Schritt: An den Netzbetreiber eskalieren" in html
    assert "Nächster Schritt: download_package" not in html
    assert "Paket bereit" in html


def test_vnb_membership_change_passes_parsed_after_facts(app_module, monkeypatch):
    submit = MagicMock(return_value={"error": None, "state": "prepared"})
    monkeypatch.setattr(app_module.dashboard_module, "leg_submit_vnb_mutation", submit)
    client = app_module.web.test_client()
    _set_session(client)

    response = client.post(
        "/leg/community/community-1/vnb-mutations",
        data={
            "csrf_token": "csrf-secret",
            "mutation_id": "mutation-2",
            "participant_id": "building-2",
            "mutation_type": "change",
            "effective_date": "2026-10-01",
            "source_agreement_id": "agreement-v3",
            "after_facts": '{"status": "confirmed", "access_roles": ["documents"]}',
        },
    )

    assert response.status_code == 302
    submit.assert_called_once_with(
        "community-1",
        "building-session",
        "mutation-2",
        "building-2",
        "change",
        "2026-10-01",
        "agreement-v3",
        {"status": "confirmed", "access_roles": ["documents"]},
    )


def test_vnb_membership_change_rejects_malformed_after_facts(app_module, monkeypatch):
    submit = MagicMock(return_value={"error": None, "state": "prepared"})
    monkeypatch.setattr(app_module.dashboard_module, "leg_submit_vnb_mutation", submit)
    client = app_module.web.test_client()
    _set_session(client)

    for bad in ('{"status": "confirmed"', '"not-an-object"', "[1, 2]"):
        data = {
            "csrf_token": "csrf-secret",
            "mutation_id": "mutation-3",
            "participant_id": "building-2",
            "mutation_type": "change",
            "effective_date": "2026-10-01",
            "source_agreement_id": "agreement-v3",
            "after_facts": bad,
        }
        response = client.post("/leg/community/community-1/vnb-mutations", data=data)
        assert response.status_code == 400
    submit.assert_not_called()


def test_change_mutation_rejects_unknown_after_fields(monkeypatch):
    import vnb_exchange

    members = [
        {
            "building_id": "building-2",
            "status": "confirmed",
            "role": "member",
            "access_roles": ["membership"],
        }
    ]
    monkeypatch.setattr(
        vnb_exchange.db,
        "fetch_community_with_members",
        lambda community_id: {"community_id": community_id, "members": members},
    )
    monkeypatch.setattr(
        vnb_exchange.community_access,
        "allows",
        lambda member, capability: True,
    )

    with pytest.raises(
        vnb_exchange.ParticipantMutationInvalid, match="unbekannte Felder"
    ):
        vnb_exchange.submit_membership_mutation(
            vnb_exchange.ParticipantMutationSubmission(
                "mutation-4",
                "community-1",
                "building-2",
                "actor-1",
                "change",
                "2026-10-01",
                "agreement-v3",
                {"status": "confirmed", "newsletter": True},
            )
        )


def test_vnb_membership_change_rejects_nan_and_infinity_constants(
    app_module, monkeypatch
):
    submit = MagicMock(return_value={"error": None, "state": "prepared"})
    monkeypatch.setattr(app_module.dashboard_module, "leg_submit_vnb_mutation", submit)
    client = app_module.web.test_client()
    _set_session(client)

    for bad in ('{"status": NaN}', '{"status": Infinity}'):
        response = client.post(
            "/leg/community/community-1/vnb-mutations",
            data={
                "csrf_token": "csrf-secret",
                "mutation_id": "mutation-5",
                "participant_id": "building-2",
                "mutation_type": "change",
                "effective_date": "2026-10-01",
                "source_agreement_id": "agreement-v3",
                "after_facts": bad,
            },
        )
        assert response.status_code == 400
    submit.assert_not_called()


def test_change_mutation_rejects_building_id_in_after_facts(monkeypatch):
    import vnb_exchange

    members = [
        {
            "building_id": "building-2",
            "status": "confirmed",
            "role": "member",
            "access_roles": ["membership"],
        }
    ]
    monkeypatch.setattr(
        vnb_exchange.db,
        "fetch_community_with_members",
        lambda community_id: {"community_id": community_id, "members": members},
    )
    monkeypatch.setattr(
        vnb_exchange.community_access,
        "allows",
        lambda member, capability: True,
    )

    with pytest.raises(
        vnb_exchange.ParticipantMutationInvalid, match="unbekannte Felder"
    ):
        vnb_exchange.submit_membership_mutation(
            vnb_exchange.ParticipantMutationSubmission(
                "mutation-6",
                "community-1",
                "building-2",
                "actor-1",
                "change",
                "2026-10-01",
                "agreement-v3",
                {"building_id": "building-3"},
            )
        )
