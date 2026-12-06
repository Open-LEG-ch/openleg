# SPDX-License-Identifier: AGPL-3.0-or-later
import pytest
from flask import Flask

from operator_api import CAPABILITIES


def challenge_scope(challenge):
    import re

    (scope,) = re.findall(r'scope="([^"]*)"', challenge)
    return scope.split()


def test_metadata():
    from oauth_server import oauth_bp

    app = Flask(__name__)
    app.config.update(
        OAUTH_ISSUER="https://auth.example", OAUTH_RESOURCE="https://mcp.example/mcp"
    )
    app.register_blueprint(oauth_bp)
    response = app.test_client().get("/.well-known/oauth-authorization-server")
    assert response.status_code == 200
    body = response.json
    assert body["issuer"] == "https://auth.example"
    assert body["authorization_endpoint"] == "https://auth.example/oauth/authorize"
    assert body["token_endpoint"] == "https://auth.example/oauth/token"
    assert body["response_types_supported"] == ["code"]
    assert body["grant_types_supported"] == ["authorization_code", "refresh_token"]
    assert body["code_challenge_methods_supported"] == ["S256"]
    assert body["token_endpoint_auth_methods_supported"] == ["none"]
    assert body["authorization_response_iss_parameter_supported"] is True


def test_sidecar_requires_oauth_and_publishes_metadata(monkeypatch):
    import asyncio

    import httpx

    from mcp_sidecar.server import create_app

    monkeypatch.setenv("OPENLEG_MCP_ENABLED", "true")
    monkeypatch.setenv("OPENLEG_OAUTH_ISSUER", "https://auth.example")
    monkeypatch.setenv("OPENLEG_MCP_RESOURCE", "https://mcp.example/mcp")
    monkeypatch.setenv("OPENLEG_OAUTH_INTROSPECTION_SECRET", "s" * 64)
    app = create_app()

    async def check():
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app), base_url="http://localhost"
            ) as c,
        ):
            r = await c.get("/.well-known/oauth-protected-resource")
            assert r.status_code == 200
            from jsonschema import Draft202012Validator, FormatChecker

            Draft202012Validator(
                {
                    "type": "object",
                    "required": ["resource", "authorization_servers"],
                    "properties": {
                        "resource": {"type": "string", "format": "uri"},
                        "authorization_servers": {
                            "type": "array",
                            "minItems": 1,
                            "items": {"type": "string", "format": "uri"},
                        },
                        "bearer_methods_supported": {
                            "type": "array",
                            "items": {"enum": ["header", "body", "query"]},
                        },
                    },
                },
                format_checker=FormatChecker(),
            ).validate(r.json())
            assert r.json()["scopes_supported"] == sorted(CAPABILITIES)
            assert r.json()["resource"] == "https://mcp.example/mcp"
            assert r.json()["authorization_servers"] == ["https://auth.example"]
            r = await c.post("/mcp", headers={"Authorization": "Bearer olk_static"})
            assert r.status_code == 401
            assert 'scope="' in r.headers["www-authenticate"]
            assert (
                'resource_metadata="https://mcp.example/.well-known/oauth-protected-resource"'
                in r.headers["www-authenticate"]
            )

    asyncio.run(check())


def test_sidecar_rejects_invalid_identity(monkeypatch):
    import asyncio
    import time

    import httpx
    from flask import Flask, jsonify

    from mcp_sidecar.server import create_app
    from tests.test_mcp_sidecar_postgres import operator_server

    upstream = Flask(__name__)
    identity = {
        "active": True,
        "iss": "https://auth.example",
        "aud": "https://mcp.example/mcp",
        "exp": time.time() + 300,
        "scope": "community:leg billing.read",
        "community_id": "leg",
        "downstream_token": "olk_separate",
    }

    @upstream.post("/oauth/introspect")
    def introspect():
        return jsonify(identity)

    monkeypatch.setenv("OPENLEG_MCP_ENABLED", "true")
    monkeypatch.setenv("OPENLEG_OAUTH_ISSUER", "https://auth.example")
    monkeypatch.setenv("OPENLEG_MCP_RESOURCE", "https://mcp.example/mcp")
    monkeypatch.setenv("OPENLEG_OAUTH_INTROSPECTION_SECRET", "s" * 64)
    with operator_server(upstream) as origin:
        monkeypatch.setenv("OPENLEG_OPERATOR_ORIGIN", origin)
        app = create_app()

        async def check():
            async with (
                app.router.lifespan_context(app),
                httpx.AsyncClient(
                    transport=httpx.ASGITransport(app), base_url="http://localhost"
                ) as c,
            ):
                for key, value in [
                    ("iss", "https://wrong.example"),
                    ("aud", "https://wrong.example"),
                    ("exp", 0),
                    ("scope", "community:other billing.read"),
                    ("active", False),
                ]:
                    previous = identity[key]
                    identity[key] = value
                    r = await c.post(
                        "/mcp", headers={"Authorization": "Bearer ola_access"}
                    )
                    assert r.status_code == 401, key
                    identity[key] = previous

        asyncio.run(check())


def test_oauth_startup_and_metadata_shapes():
    from jsonschema import Draft202012Validator, FormatChecker

    from oauth_server import init_oauth

    app = Flask(__name__)
    app.config.update(
        OAUTH_ISSUER="https://auth.example",
        OAUTH_RESOURCE="https://mcp.example/mcp",
        OAUTH_DOWNSTREAM_KEY="0123456789abcdef" * 4,  # gitleaks:allow
        OAUTH_INTROSPECTION_SECRET="s" * 64,
        OAUTH_CLIENTS={
            "host": {"name": "Host", "redirect_uris": ["https://host.example/cb"]}
        },
    )
    init_oauth(app)
    metadata = app.test_client().get("/.well-known/oauth-authorization-server").json
    Draft202012Validator(
        {
            "type": "object",
            "required": [
                "issuer",
                "authorization_endpoint",
                "token_endpoint",
                "response_types_supported",
            ],
            "properties": {
                **{
                    k: {"type": "string", "format": "uri"}
                    for k in ("issuer", "authorization_endpoint", "token_endpoint")
                },
                **{
                    k: {
                        "type": "array",
                        "minItems": 1,
                        "uniqueItems": True,
                        "items": {"type": "string"},
                    }
                    for k in (
                        "response_types_supported",
                        "grant_types_supported",
                        "code_challenge_methods_supported",
                        "token_endpoint_auth_methods_supported",
                    )
                },
            },
        },
        format_checker=FormatChecker(),
    ).validate(metadata)


def test_oauth_secrets_redacted(caplog):
    import logging

    from mcp_sidecar.server import redact_transport_logs

    redact_transport_logs()
    # Fake values in each credential format; redaction must hide all of them.
    samples = ["ola_accesssample", "olc_codesample", "olk_downstreamsample"]
    with caplog.at_level(logging.WARNING):
        logging.getLogger("oauth.test").warning(
            "Transport failed: %s", " ".join(samples)
        )
        logging.getLogger("oauth.test").warning(
            "Authorization: Bearer introspection_secret"
        )
    assert all(sample not in caplog.text for sample in samples)
    assert "introspection_secret" not in caplog.text


def test_compose_oauth_configuration():
    from pathlib import Path

    import yaml

    config = yaml.safe_load(Path("compose.mcp.yml").read_text())["services"]
    env = config["mcp"]["environment"]
    assert env["OPENLEG_OAUTH_ISSUER"] == "http://localhost:8081"
    assert env["OPENLEG_MCP_RESOURCE"] == "http://localhost:8081/mcp"
    assert env["OPENLEG_OAUTH_INTROSPECTION_SECRET"]
    assert env["OPENLEG_OPERATOR_ORIGIN"] == "http://127.0.0.1:5000"
    assert config["mcp"]["network_mode"] == "service:flask"
    assert config["flask"]["environment"]["OPENLEG_OAUTH_CLIENTS"]
    assert config["flask"]["environment"]["OPENLEG_OAUTH_DOWNSTREAM_KEY"]
    assert "OPENLEG_OAUTH_DOWNSTREAM_KEY" not in env
    routes = Path("Caddyfile.mcp").read_text()
    for path in (
        "/.well-known/oauth-protected-resource*",
        "/.well-known/oauth-authorization-server",
        "/oauth/*",
    ):
        assert path in routes


def test_downstream_key_required_at_startup(monkeypatch):
    import pytest

    from oauth_server import init_oauth

    monkeypatch.delenv("OPENLEG_OAUTH_DOWNSTREAM_KEY", raising=False)
    for key in (None, "", "short", "k" * 64, "0" * 64, "0123456789abcdef" * 4):
        app = Flask(__name__)
        app.config.update(
            OAUTH_ISSUER="https://auth.example",
            OAUTH_RESOURCE="https://mcp.example/mcp",
            OAUTH_INTROSPECTION_SECRET="0123456789abcdef" * 4,  # gitleaks:allow
            OAUTH_CLIENTS={},
        )
        if key is not None:
            app.config["OAUTH_DOWNSTREAM_KEY"] = key
        with pytest.raises(ValueError, match="downstream key"):
            init_oauth(app)


@pytest.mark.parametrize("mode", ["legacy", "2026-07-28"])
def test_oauth_gate_covers_both_protocol_eras(monkeypatch, mode):
    """The bearer gate reads the JSON-RPC body, whatever era the client uses."""
    import asyncio

    import httpx2
    from flask import Flask, jsonify
    from mcp import Client, MCPError
    from mcp.client.streamable_http import streamable_http_client

    from mcp_sidecar.server import create_app
    from tests.test_mcp_sidecar_postgres import operator_server

    upstream = Flask(__name__)
    calls = []

    @upstream.get("/api/v1/search")
    def search():
        return jsonify({"items": ["public result"]})

    @upstream.route("/<path:path>", methods=["GET", "POST"])
    def other(path):
        calls.append(path)
        return jsonify(active=False)

    monkeypatch.setenv("OPENLEG_MCP_ENABLED", "true")
    monkeypatch.setenv("OPENLEG_OAUTH_ISSUER", "https://auth.example")
    monkeypatch.setenv("OPENLEG_MCP_RESOURCE", "https://mcp.example/mcp")
    monkeypatch.setenv("OPENLEG_OAUTH_INTROSPECTION_SECRET", "s" * 64)
    with operator_server(upstream) as origin:
        monkeypatch.setenv("OPENLEG_OPERATOR_ORIGIN", origin)
        app = create_app()

        async def check():
            async with (
                app.router.lifespan_context(app),
                httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app)) as http,
                Client(
                    streamable_http_client("http://localhost/mcp", http_client=http),
                    mode=mode,
                ) as client,
            ):
                result = await client.call_tool(
                    "search_municipalities", {"q": "Dietikon"}
                )
                assert not result.is_error
                assert result.structured_content == {"items": ["public result"]}
                # Anonymous protected requests stop at the HTTP 401 challenge.
                # The SDK reports that 401 as -32603, not the tool boundary's
                # -32011.
                with pytest.raises(MCPError) as denied:
                    await client.call_tool(
                        "list_billing_periods", {"community_id": "leg"}
                    )
                assert denied.value.code == -32603
                with pytest.raises(MCPError) as denied:
                    await client.read_resource("openleg://communities/leg/summary")
                assert denied.value.code == -32603

        asyncio.run(check())
    assert calls == []


def test_oauth_anonymous_public_and_protected_requests(monkeypatch):
    import asyncio
    import json

    import httpx
    from flask import Flask, jsonify

    from mcp_sidecar.server import create_app
    from tests.test_mcp_sidecar_postgres import operator_server

    upstream = Flask(__name__)

    @upstream.post("/oauth/introspect")
    def introspect():
        return jsonify(active=False)

    @upstream.get("/api/v1/search")
    def search():
        return jsonify({"items": ["public result"]})

    monkeypatch.setenv("OPENLEG_MCP_ENABLED", "true")
    monkeypatch.setenv("OPENLEG_OAUTH_ISSUER", "https://auth.example")
    monkeypatch.setenv("OPENLEG_MCP_RESOURCE", "https://mcp.example/mcp")
    monkeypatch.setenv("OPENLEG_OAUTH_INTROSPECTION_SECRET", "s" * 64)
    with operator_server(upstream) as origin:
        monkeypatch.setenv("OPENLEG_OPERATOR_ORIGIN", origin)
        app = create_app()

        async def check():
            async with (
                app.router.lifespan_context(app),
                httpx.AsyncClient(
                    transport=httpx.ASGITransport(app),
                    base_url="http://localhost",
                    headers={"Accept": "application/json, text/event-stream"},
                ) as client,
            ):

                def call(name):
                    return {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "tools/call",
                        "params": {"name": name, "arguments": {"q": "Dietikon"}},
                    }

                response = await client.post("/mcp", json=call("search_municipalities"))
                assert response.status_code == 200
                assert response.json()["result"]["structuredContent"] == {
                    "items": ["public result"]
                }
                for method in ("initialize", "tools/list", "resources/templates/list"):
                    payload = {"jsonrpc": "2.0", "id": 1, "method": method}
                    if method == "initialize":
                        payload["params"] = {
                            "protocolVersion": "2025-03-26",
                            "capabilities": {},
                            "clientInfo": {"name": "test", "version": "1"},
                        }
                    assert (await client.post("/mcp", json=payload)).status_code == 200
                challenges = []
                protected = [
                    call("list_billing_periods"),
                    {
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "resources/read",
                        "params": {"uri": "openleg://communities/leg/summary"},
                    },
                ]
                malformed_call = call("search_municipalities")
                malformed_call["params"]["name"] = []
                for payload in [
                    malformed_call,
                    *protected,
                    [call("search_municipalities"), protected[0]],
                ]:
                    response = await client.post("/mcp", json=payload)
                    assert response.status_code == 401
                    assert "resource_metadata=" in response.headers["www-authenticate"]
                    assert "scope=" in response.headers["www-authenticate"]
                    challenges.append(response.headers["www-authenticate"])
                # A bad token gets the challenge for a call with no known tool:
                # every capability, so re-authorization keeps the whole grant.
                challenge = challenges[0]
                assert challenge_scope(challenge) == sorted(CAPABILITIES)
                for authorization in ("", "Bearer olk_static", "Bearer ola_invalid"):
                    response = await client.post(
                        "/mcp",
                        json=call("search_municipalities"),
                        headers={"Authorization": authorization},
                    )
                    assert response.status_code == 401
                    assert response.headers["www-authenticate"] == challenge
                response = await client.post(
                    "/mcp", content=b"{", headers={"Content-Type": "application/json"}
                )
                assert response.status_code == 400
                assert response.json()["error"]["code"] == -32700
                response = await client.post("/mcp", content=b" " * (1024 * 1024 + 1))
                assert response.status_code == 413
                # Inspect exact raw bytes at the SDK boundary, including a batch.
                # The SDK itself currently rejects batches, after replay.
                response = await client.post(
                    "/mcp",
                    content=json.dumps([call("search_municipalities")]).encode(),
                    headers={"Content-Type": "application/json"},
                )
                assert response.status_code != 401

        asyncio.run(check())


def test_oauth_challenge_asks_only_for_what_the_request_needs(monkeypatch):
    import asyncio

    import httpx
    from flask import Flask, jsonify

    from mcp_sidecar.server import create_app
    from tests.test_mcp_sidecar import session
    from tests.test_mcp_sidecar_postgres import operator_server

    upstream = Flask(__name__)

    @upstream.post("/oauth/introspect")
    def introspect():
        return jsonify(active=False)

    monkeypatch.setenv("OPENLEG_MCP_ENABLED", "true")
    monkeypatch.setenv("OPENLEG_OAUTH_ISSUER", "https://auth.example")
    monkeypatch.setenv("OPENLEG_MCP_RESOURCE", "https://mcp.example/mcp")
    monkeypatch.setenv("OPENLEG_OAUTH_INTROSPECTION_SECRET", "s" * 64)
    with operator_server(upstream) as origin:
        monkeypatch.setenv("OPENLEG_OPERATOR_ORIGIN", origin)
        app = create_app()

        async def check():
            async with app.router.lifespan_context(app):
                async with session(app) as anonymous:
                    tools = (await anonymous.list_tools()).tools
                needed = {
                    tool.name: tool.meta["x-openleg-capability"]
                    for tool in tools
                    if tool.meta and "x-openleg-capability" in tool.meta
                }
                assert needed["list_billing_periods"] == "billing.read"
                assert needed["submit_formation"] == "formation.mutate"
                assert needed["respond_invoice_case"] == "cases.mutate"
                assert needed["confirm_payment_match"] == "payments.mutate"
                assert set(needed.values()) <= CAPABILITIES

                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app),
                    base_url="http://localhost",
                    headers={"Accept": "application/json, text/event-stream"},
                ) as client:

                    def call(name, request_id=1):
                        return {
                            "jsonrpc": "2.0",
                            "id": request_id,
                            "method": "tools/call",
                            "params": {"name": name, "arguments": {}},
                        }

                    async def scope(payload):
                        response = await client.post("/mcp", json=payload)
                        assert response.status_code == 401, payload
                        challenge = response.headers["www-authenticate"]
                        assert challenge.startswith(
                            'Bearer resource_metadata="https://mcp.example/'
                            '.well-known/oauth-protected-resource", scope="'
                        )
                        return challenge_scope(challenge)

                    for name, capability in needed.items():
                        assert await scope(call(name)) == [capability], name
                    summary = {
                        "jsonrpc": "2.0",
                        "id": 9,
                        "method": "resources/read",
                        "params": {"uri": "openleg://communities/leg/summary"},
                    }
                    # The summary's formation, open-case and billing sections.
                    assert await scope(summary) == [
                        "billing.read",
                        "cases.read",
                        "formation.read",
                    ]
                    assert await scope(
                        [
                            call("search_municipalities"),
                            call("list_billing_periods", 2),
                            call("confirm_payment_match", 3),
                            call("list_payment_matches", 4),
                        ]
                    ) == ["billing.read", "payments.mutate", "payments.read"]
                    assert await scope([summary, call("submit_formation", 2)]) == [
                        "billing.read",
                        "cases.read",
                        "formation.mutate",
                        "formation.read",
                    ]
                    # Nothing names a known tool: the challenge cannot narrow.
                    for payload in (
                        call("no_such_tool"),
                        [call("list_billing_periods"), call("no_such_tool", 2)],
                        {"jsonrpc": "2.0", "id": 1, "method": "tools/call"},
                    ):
                        assert await scope(payload) == sorted(CAPABILITIES), payload

        asyncio.run(check())


def test_oauth_all_operator_capabilities_and_body_replay(monkeypatch):
    import asyncio
    import time

    from flask import Flask, jsonify, request

    from mcp_sidecar.server import create_app, operations
    from tests.test_mcp_sidecar import session
    from tests.test_mcp_sidecar_postgres import operator_server

    upstream = Flask(__name__)
    identity = {
        "active": True,
        "iss": "https://auth.example",
        "aud": "https://mcp.example/mcp",
        "exp": time.time() + 300,
        "community_id": "leg",
        "scope": "community:leg unrelated.read",
        "downstream_token": "olk_separate",
    }
    calls = []

    @upstream.post("/oauth/introspect")
    def introspect():
        assert request.headers["Authorization"] == "Bearer " + "s" * 64
        assert request.form["token"] == "ola_access"
        return jsonify(identity)

    @upstream.get("/api/operator/v1/communities/leg/billing/periods")
    def periods():
        calls.append(request.headers["Authorization"])
        return jsonify(items=[], next_cursor=None)

    monkeypatch.setenv("OPENLEG_MCP_ENABLED", "true")
    monkeypatch.setenv("OPENLEG_OAUTH_ISSUER", identity["iss"])
    monkeypatch.setenv("OPENLEG_MCP_RESOURCE", identity["aud"])
    monkeypatch.setenv("OPENLEG_OAUTH_INTROSPECTION_SECRET", "s" * 64)
    with operator_server(upstream) as origin:
        monkeypatch.setenv("OPENLEG_OPERATOR_ORIGIN", origin)
        app = create_app()

        async def check():
            async with (
                app.router.lifespan_context(app),
                session(app, {"Authorization": "Bearer ola_access"}) as sdk,
            ):
                needed = {
                    tool.name: tool.meta["x-openleg-capability"]
                    for tool in (await sdk.list_tools()).tools
                    if tool.meta and "x-openleg-capability" in tool.meta
                }
                tools = {name: {} for name in operations()}
                tools.update(
                    {
                        "preview_formation_submission": {},
                        "submit_formation": {},
                        "preview_membership_mutation": {
                            "mutation_id": "m1",
                            "source_agreement_id": "agreement1",
                            "participant_id": "p1",
                            "mutation_type": "exit",
                            "effective_date": "2027-01-01",
                        },
                        "submit_membership_mutation": {
                            "mutation_id": "m1",
                            "source_agreement_id": "agreement1",
                            "participant_id": "p1",
                            "mutation_type": "exit",
                            "effective_date": "2027-01-01",
                        },
                        "respond_invoice_case": {
                            "case_id": 1,
                            "message": "Answer",
                            "status": "resolved",
                            "idempotency_key": "test-key",
                        },
                        "confirm_payment_match": {
                            "entry_id": 1,
                            "invoice_id": 1,
                            "idempotency_key": "test-key",
                        },
                    }
                )
                assert set(tools) == set(needed)
                for name, arguments in tools.items():
                    result = await sdk.call_tool(
                        name, {"community_id": "leg", **arguments}
                    )
                    assert result.is_error, name
                    assert result.content[0].text == "forbidden", (name, result)
                    assert result.structured_content == {
                        "code": "capability_denied",
                        "field": None,
                        "retryable": False,
                        "capability": needed[name],
                    }
                    result = await sdk.call_tool(
                        name, {"community_id": "other", **arguments}
                    )
                    assert result.is_error and result.content[0].text == "not_found", (
                        name,
                        result,
                    )
                assert not calls
                identity["scope"] = "community:leg billing.read"
                result = await sdk.call_tool(
                    "list_billing_periods", {"community_id": "leg"}
                )
                assert not result.is_error
                assert result.structured_content == {"items": [], "next_cursor": None}
                assert calls == ["Bearer olk_separate"]
                # Simulate loss of the endpoint identity at the SDK boundary.
                # Operator tools must still fail closed with the stable RPC error.
                import pytest
                from mcp.server.streamable_http_manager import (
                    StreamableHTTPSessionManager,
                )
                from mcp.shared.exceptions import MCPError

                original = StreamableHTTPSessionManager.handle_request

                async def without_identity(self, scope, receive, send):
                    scope.pop("oauth_identity", None)
                    return await original(self, scope, receive, send)

                monkeypatch.setattr(
                    StreamableHTTPSessionManager, "handle_request", without_identity
                )
                with pytest.raises(MCPError) as denied:
                    await sdk.call_tool("list_billing_periods", {"community_id": "leg"})
                assert denied.value.error.code == -32011
                assert denied.value.error.data["code"] == "authentication_required"
                assert calls == ["Bearer olk_separate"]

        asyncio.run(check())


def test_sidecar_reports_introspection_unavailable(monkeypatch):
    import asyncio

    import httpx

    from mcp_sidecar.server import create_app

    monkeypatch.setenv("OPENLEG_MCP_ENABLED", "true")
    monkeypatch.setenv("OPENLEG_OAUTH_ISSUER", "https://auth.example")
    monkeypatch.setenv("OPENLEG_MCP_RESOURCE", "https://mcp.example/mcp")
    monkeypatch.setenv("OPENLEG_OAUTH_INTROSPECTION_SECRET", "s" * 64)
    app = create_app()
    result = None

    async def upstream(self, request):
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", upstream)

    async def check():
        nonlocal result
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app), base_url="http://localhost"
            ) as client,
        ):
            for result in (
                httpx.ConnectError("offline"),
                httpx.Response(503, json={"error": "temporarily_unavailable"}),
                httpx.Response(200, text="not JSON"),
                httpx.Response(200, json=[]),
                # A 200 with malformed fields is an upstream fault, not a
                # verdict on the token.
                httpx.Response(200, json={"active": True, "scope": None}),
                httpx.Response(200, json={"active": "yes"}),
                httpx.Response(200, json={}),
                httpx.Response(
                    200,
                    json={
                        "active": True,
                        "scope": "community:leg billing.read",
                        "community_id": "leg",
                        "iss": "https://auth.example",
                        "aud": "https://mcp.example/mcp",
                        "exp": True,
                        "downstream_token": "olk_x",
                    },
                ),
            ):
                response = await client.post(
                    "/mcp", headers={"Authorization": "Bearer ola_access"}
                )
                assert response.status_code == 503
                assert response.json() == {"error": "temporarily_unavailable"}
                assert response.headers["retry-after"] == "5"
                assert response.headers["cache-control"] == "no-store"
                assert "www-authenticate" not in response.headers

    asyncio.run(check())


def test_client_name_matches_storage_limit():
    import pytest

    from oauth_server import init_oauth

    def configured(name):
        app = Flask(__name__)
        app.config.update(
            OAUTH_ISSUER="https://auth.example",
            OAUTH_RESOURCE="https://mcp.example/mcp",
            OAUTH_DOWNSTREAM_KEY="0123456789abcdef" * 4,  # gitleaks:allow
            OAUTH_INTROSPECTION_SECRET="s" * 64,
            OAUTH_CLIENTS={
                "host": {"name": name, "redirect_uris": ["https://host.example/cb"]}
            },
        )
        return app

    init_oauth(configured("n" * 128))
    with pytest.raises(ValueError, match="client name"):
        init_oauth(configured("n" * 129))


@pytest.mark.parametrize(
    "parameter", ["iss", "code", "state", "error", "error_description", "error_uri"]
)
def test_redirect_uri_cannot_preset_an_authorization_response_parameter(parameter):
    from oauth_server import init_oauth

    def configured(uri):
        app = Flask(__name__)
        app.config.update(
            OAUTH_ISSUER="https://auth.example",
            OAUTH_RESOURCE="https://mcp.example/mcp",
            OAUTH_DOWNSTREAM_KEY="0123456789abcdef" * 4,  # gitleaks:allow
            OAUTH_INTROSPECTION_SECRET="s" * 64,
            OAUTH_CLIENTS={"host": {"name": "Host", "redirect_uris": [uri]}},
        )
        return app

    init_oauth(configured("https://host.example/cb?registered=yes"))
    with pytest.raises(ValueError, match="redirect URI"):
        init_oauth(configured(f"https://host.example/cb?registered=yes&{parameter}=x"))


def test_refresh_secret_redacted(caplog):
    import logging

    from mcp_sidecar.server import redact_transport_logs

    redact_transport_logs()
    with caplog.at_level(logging.WARNING):
        logging.getLogger(__name__).warning("refresh token olr_refreshsecret")
    assert "olr_refreshsecret" not in caplog.text


def test_upstream_calls_pass_the_https_redirect_behind_tls(monkeypatch):
    """Production Flask redirects plain HTTP unless the edge marks it as HTTPS.

    The sidecar reaches Flask on loopback behind the same TLS edge, so public
    reads, introspection and operator calls must not be redirected.
    """
    import asyncio
    import time

    from flask import Flask, jsonify
    from flask_talisman import Talisman

    from mcp_sidecar.server import create_app
    from tests.test_mcp_sidecar import session
    from tests.test_mcp_sidecar_postgres import operator_server

    upstream = Flask(__name__)
    Talisman(upstream, force_https=True, content_security_policy=None)
    identity = {
        "active": True,
        "iss": "https://auth.example",
        "aud": "https://mcp.example/mcp",
        "exp": time.time() + 300,
        "community_id": "leg",
        "scope": "community:leg billing.read",
        "downstream_token": "olk_separate",
    }

    @upstream.post("/oauth/introspect")
    def introspect():
        return jsonify(identity)

    @upstream.get("/api/v1/search")
    def search():
        return jsonify(query="Baden", count=0, limit=10, results=[])

    @upstream.get("/api/operator/v1/communities/leg/billing/periods")
    def periods():
        return jsonify(items=[], next_cursor=None)

    monkeypatch.setenv("OPENLEG_MCP_ENABLED", "true")
    monkeypatch.setenv("OPENLEG_OAUTH_ISSUER", identity["iss"])
    monkeypatch.setenv("OPENLEG_MCP_RESOURCE", identity["aud"])
    monkeypatch.setenv("OPENLEG_OAUTH_INTROSPECTION_SECRET", "s" * 64)
    with operator_server(upstream) as origin:
        monkeypatch.setenv("OPENLEG_OPERATOR_ORIGIN", origin)
        app = create_app()

        async def check():
            async with app.router.lifespan_context(app):
                async with session(app) as sdk:
                    result = await sdk.call_tool(
                        "search_municipalities", {"q": "Baden"}
                    )
                    assert not result.is_error, result
                    assert result.structured_content["query"] == "Baden"
                async with session(app, {"Authorization": "Bearer ola_access"}) as sdk:
                    result = await sdk.call_tool(
                        "list_billing_periods", {"community_id": "leg"}
                    )
                    assert not result.is_error, result

        asyncio.run(check())


# "auto" probes server/discover; a pinned version would skip the probe and
# synthesize empty capabilities.
@pytest.mark.parametrize("mode", ["legacy", "auto"])
def test_resources_are_declared_and_list_only_the_grant_summary(monkeypatch, mode):
    """Hosts that trust declared capabilities find the grant's summary."""
    import asyncio
    import json
    import time

    import httpx2
    from flask import Flask, jsonify
    from mcp import Client, MCPError
    from mcp.client.streamable_http import streamable_http_client
    from mcp_types.version import MODERN_PROTOCOL_VERSIONS

    from mcp_sidecar.server import create_app
    from tests.test_mcp_sidecar_postgres import operator_server

    upstream = Flask(__name__)
    identity = {
        "active": True,
        "iss": "https://auth.example",
        "aud": "https://mcp.example/mcp",
        "exp": time.time() + 300,
        "community_id": "leg",
        "scope": "community:leg billing.read",
        "downstream_token": "olk_separate",
    }

    @upstream.post("/oauth/introspect")
    def introspect():
        return jsonify(identity)

    @upstream.get("/api/operator/v1/communities/leg/billing/periods")
    def periods():
        return jsonify(items=[], next_cursor=None)

    monkeypatch.setenv("OPENLEG_MCP_ENABLED", "true")
    monkeypatch.setenv("OPENLEG_OAUTH_ISSUER", identity["iss"])
    monkeypatch.setenv("OPENLEG_MCP_RESOURCE", identity["aud"])
    monkeypatch.setenv("OPENLEG_OAUTH_INTROSPECTION_SECRET", "s" * 64)
    with operator_server(upstream) as origin:
        monkeypatch.setenv("OPENLEG_OPERATOR_ORIGIN", origin)
        app = create_app()

        def client(http):
            return Client(
                streamable_http_client("http://localhost/mcp", http_client=http),
                mode=mode,
            )

        async def check():
            async with app.router.lifespan_context(app):
                async with (
                    httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app)) as http,
                    client(http) as anonymous,
                ):
                    modern = anonymous.protocol_version in MODERN_PROTOCOL_VERSIONS
                    assert modern == (mode == "auto"), anonymous.protocol_version
                    assert anonymous.server_capabilities.resources is not None
                    assert (await anonymous.list_resources()).resources == []
                    # Anonymous reads still stop at the HTTP 401 challenge.
                    with pytest.raises(MCPError):
                        await anonymous.read_resource(
                            "openleg://communities/leg/summary"
                        )
                async with (
                    httpx2.AsyncClient(
                        transport=httpx2.ASGITransport(app=app),
                        headers={"Authorization": "Bearer ola_access"},
                    ) as http,
                    client(http) as granted,
                ):
                    assert granted.server_capabilities.resources is not None
                    listed = (await granted.list_resources()).resources
                    assert [str(r.uri) for r in listed] == [
                        "openleg://communities/leg/summary"
                    ]
                    assert listed[0].mime_type == "application/json"
                    # The listed URI reads with today's per-section checks:
                    # only billing.read is granted.
                    result = await granted.read_resource(str(listed[0].uri))
                    summary = json.loads(result.contents[0].text)
                    assert summary["formation"] == {
                        "available": False,
                        "reason": "forbidden",
                    }
                    assert summary["open_invoice_cases"] == {
                        "available": False,
                        "reason": "forbidden",
                    }
                    assert summary["latest_billing_period"] == {
                        "available": True,
                        "item": None,
                    }

        asyncio.run(check())


CONFIRMATION_ID = "0f0e0d0c-0b0a-4908-8706-050403020100"


@pytest.mark.parametrize(
    ("app_origin", "upstream_url", "expected"),
    [
        # Without its own setting, the browser-facing origin is the issuer's.
        (
            None,
            f"/leg/community/leg/operator-api/confirmations/{CONFIRMATION_ID}",
            f"https://auth.example/leg/community/leg/operator-api/confirmations/{CONFIRMATION_ID}",
        ),
        (
            "https://app.example",
            f"/leg/community/leg/operator-api/confirmations/{CONFIRMATION_ID}",
            f"https://app.example/leg/community/leg/operator-api/confirmations/{CONFIRMATION_ID}",
        ),
        # Anything but this community's confirmation path is refused.
        (None, "https://evil.example/phish", None),
        (
            None,
            f"/leg/community/other/operator-api/confirmations/{CONFIRMATION_ID}",
            None,
        ),
        (
            None,
            f"//evil.example/leg/community/leg/operator-api/confirmations/{CONFIRMATION_ID}",
            None,
        ),
        (
            None,
            f"/leg/community/leg/operator-api/confirmations/{CONFIRMATION_ID}?x=1",
            None,
        ),
        # Another request in the same LEG.
        (
            None,
            "/leg/community/leg/operator-api/confirmations/"
            + "1" * 8
            + CONFIRMATION_ID[8:],
            None,
        ),
    ],
)
def test_submit_returns_an_absolute_confirmation_link(
    monkeypatch, app_origin, upstream_url, expected
):
    import asyncio
    import time

    from flask import Flask, jsonify, request

    from mcp_sidecar.server import create_app
    from tests.test_mcp_sidecar import session
    from tests.test_mcp_sidecar_postgres import operator_server

    upstream = Flask(__name__)
    identity = {
        "active": True,
        "iss": "https://auth.example",
        "aud": "https://mcp.example/mcp",
        "exp": time.time() + 300,
        "community_id": "leg",
        "scope": "community:leg formation.mutate",
        "downstream_token": "olk_separate",
    }

    @upstream.post("/oauth/introspect")
    def introspect():
        return jsonify(identity)

    @upstream.post("/api/operator/v1/communities/leg/formation/submissions")
    def submit():
        assert "dry_run" not in request.args
        return jsonify(
            schema_version="1",
            state="awaiting_confirmation",
            request_id=CONFIRMATION_ID,
            payload_fingerprint="f" * 64,
            confirmation_url=upstream_url,
        ), 202

    monkeypatch.setenv("OPENLEG_MCP_ENABLED", "true")
    monkeypatch.setenv("OPENLEG_OAUTH_ISSUER", identity["iss"])
    monkeypatch.setenv("OPENLEG_MCP_RESOURCE", identity["aud"])
    monkeypatch.setenv("OPENLEG_OAUTH_INTROSPECTION_SECRET", "s" * 64)
    if app_origin:
        monkeypatch.setenv("OPENLEG_APP_ORIGIN", app_origin)
    else:
        monkeypatch.delenv("OPENLEG_APP_ORIGIN", raising=False)
    with operator_server(upstream) as origin:
        monkeypatch.setenv("OPENLEG_OPERATOR_ORIGIN", origin)
        app = create_app()

        async def check():
            async with (
                app.router.lifespan_context(app),
                session(app, {"Authorization": "Bearer ola_access"}) as sdk,
            ):
                return await sdk.call_tool("submit_formation", {"community_id": "leg"})

        result = asyncio.run(check())
    if expected is None:
        assert result.is_error and result.content[0].text == "operator_error"
        return
    assert not result.is_error, result
    assert result.structured_content["confirmation_url"] == expected
    # Never the sidecar's upstream origin.
    assert not result.structured_content["confirmation_url"].startswith(origin)


@pytest.mark.parametrize(
    "value",
    [
        "ftp://app.example",
        "https://app.example/path",
        "https://user@app.example",
        "http://app.example",
        "https://app.example:abc",
        "https://app.example:99999",
        "https://app.example ",
        " https://app.example",
        "https://app .example",
        "https://app%20.example",
        "https://app%2e.example",
        # Browsers parse a host ending in a number as IPv4.
        "https://app.999",
        "https://0177.0.0.1",
        "https://0x7f.1",
    ],
)
def test_app_origin_must_be_an_https_origin(monkeypatch, value):
    from mcp_sidecar.server import create_app

    monkeypatch.setenv("OPENLEG_MCP_ENABLED", "true")
    monkeypatch.setenv("OPENLEG_OAUTH_ISSUER", "https://auth.example")
    monkeypatch.setenv("OPENLEG_MCP_RESOURCE", "https://mcp.example/mcp")
    monkeypatch.setenv("OPENLEG_OAUTH_INTROSPECTION_SECRET", "s" * 64)
    monkeypatch.setenv("OPENLEG_APP_ORIGIN", value)
    with pytest.raises(ValueError, match="OPENLEG_APP_ORIGIN"):
        create_app()


@pytest.mark.parametrize(
    "issuer", ["https://auth.example:99999", "https://auth.example:abc"]
)
def test_default_app_origin_refuses_an_invalid_issuer_port(monkeypatch, issuer):
    """Without OPENLEG_APP_ORIGIN, links would carry the issuer's broken port."""
    from mcp_sidecar.server import create_app

    monkeypatch.setenv("OPENLEG_MCP_ENABLED", "true")
    monkeypatch.setenv("OPENLEG_OAUTH_ISSUER", issuer)
    monkeypatch.setenv("OPENLEG_MCP_RESOURCE", "https://mcp.example/mcp")
    monkeypatch.setenv("OPENLEG_OAUTH_INTROSPECTION_SECRET", "s" * 64)
    monkeypatch.delenv("OPENLEG_APP_ORIGIN", raising=False)
    with pytest.raises(ValueError, match="OAuth issuer"):
        create_app()
