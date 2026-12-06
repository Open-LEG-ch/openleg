# SPDX-License-Identifier: AGPL-3.0-or-later
"""One pre-registered public client serves local MCP hosts on any port (#1070)."""

from urllib.parse import parse_qs, urlsplit

import pytest

from tests import test_oauth_postgres as flow

interest_database = flow.interest_database
operator_http = flow.operator_http
oauth = flow.oauth
pytestmark = pytest.mark.integration

LOCAL = {
    "name": "Local MCP host",
    "redirect_uris": [
        "http://localhost/callback",
        "http://127.0.0.1/callback",
        "http://[::1]/callback",
    ],
}


@pytest.fixture
def local(oauth):
    oauth.app.config["OAUTH_CLIENTS"]["local"] = LOCAL
    return oauth


def _consent(f, redirect_uri, **changes):
    data = flow.authorize(f, client_id="local", redirect_uri=redirect_uri, **changes)
    assert f.client.get("/oauth/authorize", query_string=data).status_code == 200
    response = f.client.post(
        "/oauth/authorize",
        data={
            **data,
            "csrf_token": "csrf",
            "decision": "approve",
            "capabilities": ["billing.read"],
        },
    )
    # A browser cannot match [::1] against form-action; it gets a Refresh page.
    location = response.location or response.headers["Refresh"].split("url=", 1)[1]
    assert location.startswith(redirect_uri + "?"), location
    query = parse_qs(urlsplit(location).query)
    assert query["state"] == ["state"]
    return query["code"][0]


@pytest.mark.parametrize(
    "redirect_uri",
    [
        "http://localhost:6299/callback",
        "http://localhost:1/callback",
        "http://127.0.0.1:49152/callback",
        "http://127.0.0.1:65535/callback",
        "http://[::1]:6299/callback",
        # The registered form itself, on the default port.
        "http://localhost/callback",
    ],
)
def test_a_local_host_signs_in_on_its_own_port(local, redirect_uri):
    code = _consent(local, redirect_uri)

    response = flow.exchange(local, code, client_id="local", redirect_uri=redirect_uri)

    assert response.status_code == 200
    assert response.json["scope"] == "community:contract-leg billing.read"
    # The code is single-use.
    assert (
        flow.exchange(
            local, code, client_id="local", redirect_uri=redirect_uri
        ).status_code
        == 400
    )


@pytest.mark.parametrize(
    "other",
    [
        "http://localhost:6300/callback",
        "http://localhost/callback",
        "http://127.0.0.1:6299/callback",
        "http://[::1]:6299/callback",
        "http://localhost:6299/callback/",
    ],
)
def test_the_code_stays_bound_to_the_exact_redirect(local, other):
    code = _consent(local, "http://localhost:6299/callback")

    assert (
        flow.exchange(local, code, client_id="local", redirect_uri=other).status_code
        == 400
    )
    assert (
        flow.exchange(
            local,
            code,
            client_id="local",
            redirect_uri="http://localhost:6299/callback",
        ).status_code
        == 200
    )


@pytest.mark.parametrize(
    "redirect_uri",
    [
        # Another path, query, fragment or scheme.
        "http://localhost:6299/callback2",
        "http://localhost:6299/",
        "http://localhost:6299/callback?x=1",
        "http://localhost:6299/callback#x",
        "https://localhost:6299/callback",
        # Non-loopback or disguised hosts.
        "http://example.com:6299/callback",
        "http://localhost.example.com:6299/callback",
        "http://127.0.0.2:6299/callback",
        "http://[::2]:6299/callback",
        "http://0x7f.0.0.1:6299/callback",
        "http://2130706433:6299/callback",
        "http://[::ffff:127.0.0.1]:6299/callback",
        "http://LOCALHOST:6299/callback",
        "http://localhost.:6299/callback",
        "http://user@localhost:6299/callback",
        "http://localhost:6299@example.com/callback",
        # Ports a URL parser normalizes or refuses.
        "http://localhost:0/callback",
        "http://localhost:65536/callback",
        "http://localhost:06299/callback",
        "http://localhost:/callback",
        "http://localhost:+6299/callback",
        "http://localhost:６２９９/callback",
        "http://localhost:6299:6299/callback",
    ],
)
def test_authorization_refuses_any_other_redirect(local, redirect_uri):
    data = flow.authorize(local, client_id="local", redirect_uri=redirect_uri)

    response = local.client.get("/oauth/authorize", query_string=data)

    assert response.status_code == 400
    assert response.json == {"error": "invalid_request"}
    assert "Location" not in response.headers


def test_exchange_refuses_a_redirect_the_client_does_not_have(local):
    code = _consent(local, "http://localhost:6299/callback")
    for redirect_uri in (
        "http://example.com:6299/callback",
        "http://localhost:6299/other",
        "http://localhost:06299/callback",
    ):
        assert (
            flow.exchange(
                local, code, client_id="local", redirect_uri=redirect_uri
            ).status_code
            == 400
        )


@pytest.mark.parametrize(
    "registered,requested",
    [
        # A registered port pins it.
        (
            "http://localhost:6274/oauth/callback",
            "http://localhost:6275/oauth/callback",
        ),
        ("http://127.0.0.1:8765/callback", "http://127.0.0.1:8766/callback"),
        # Only loopback http URIs open their port.
        ("https://host.example/callback", "https://host.example:8443/callback"),
        ("https://localhost/callback", "https://localhost:8443/callback"),
    ],
)
def test_other_registered_redirects_still_match_exactly(oauth, registered, requested):
    oauth.app.config["OAUTH_CLIENTS"]["host"]["redirect_uris"] = [registered]
    for uri, status in ((requested, 400), (registered, 200)):
        response = oauth.client.get(
            "/oauth/authorize", query_string=flow.authorize(oauth, redirect_uri=uri)
        )
        assert response.status_code == status, uri


def test_another_client_cannot_use_the_local_redirects(local):
    response = local.client.get(
        "/oauth/authorize",
        query_string=flow.authorize(
            local, client_id="host", redirect_uri="http://localhost:6299/callback"
        ),
    )
    assert response.status_code == 400
    code = _consent(local, "http://localhost:6299/callback")
    assert (
        flow.exchange(
            local, code, redirect_uri="http://localhost:6299/callback"
        ).status_code
        == 400
    )


@pytest.mark.parametrize(
    "changes",
    [
        {"code_challenge_method": "plain"},
        {"code_challenge": ""},
    ],
)
def test_the_local_client_needs_pkce(local, changes):
    data = flow.authorize(
        local,
        client_id="local",
        redirect_uri="http://127.0.0.1:6299/callback",
        **changes,
    )
    response = local.client.get("/oauth/authorize", query_string=data)
    assert response.status_code == 302
    assert response.location.startswith("http://127.0.0.1:6299/callback?")
    assert parse_qs(urlsplit(response.location).query)["error"] == ["invalid_request"]


def test_the_local_client_needs_the_matching_verifier(local):
    code = _consent(local, "http://127.0.0.1:6299/callback")
    assert (
        flow.exchange(
            local,
            code,
            client_id="local",
            redirect_uri="http://127.0.0.1:6299/callback",
            code_verifier="b" * 43,
        ).status_code
        == 400
    )
