# SPDX-License-Identifier: AGPL-3.0-or-later
"""Queued confirmation mail keeps the tenant presentation from intake."""

from unittest.mock import Mock

import pytest
from flask import g, has_app_context

import email_utils
from tests import test_interest_postgres
from tests.mail_queue_helpers import process_mail
from tests.security_review_fixtures import make_web
from tests.test_registration_contract import valid_data

interest_database = test_interest_postgres.interest_database


@pytest.mark.integration
@pytest.mark.parametrize(
    ("locale", "subject_word", "has_tenant"),
    [
        ("fr_CH", "confirmer", True),
        ("de_CH", "bestätigen", True),
        ("de_CH", "bestätigen", False),
    ],
)
def test_queued_confirmation_keeps_intake_tenant(
    interest_database, monkeypatch, locale, subject_word, has_tenant
):
    send = Mock(return_value=True)
    monkeypatch.setattr(email_utils, "send_email", send)
    web = make_web(APP_BASE_URL="https://lab.example.invalid")

    @web.before_request
    def synthetic_tenant():
        if has_tenant:
            g.tenant = {
                "territory": "synthetic-lake",
                "platform_name": "Synthetic Lake",
                "city_name": "Synthetic Commune",
            }
        else:
            g.pop("tenant", None)

    client = web.test_client()
    response = client.post(
        "/api/register_full",
        json=valid_data(preferred_locale=locale),
        base_url="https://localhost",
    )
    assert response.status_code == 200
    assert not has_app_context()
    send.assert_not_called()
    assert process_mail(client)["sent"] == 1
    email, subject, body = send.call_args.args
    assert email == "user@example.ch"
    assert ("Synthetic Lake" if has_tenant else "OpenLEG") in subject
    assert subject_word in subject
    assert ("Synthetic Commune" if has_tenant else "Zürich") in body
    assert "https://lab.example.invalid/confirm/" in body
    assert "lang=" + locale.replace("_", "-") in body
