# SPDX-License-Identifier: AGPL-3.0-or-later
"""Check credential route coverage and request log redaction."""

import logging
import re
import runpy
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from http.client import HTTPConnection
from pathlib import Path
from socket import create_connection
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.parse import unquote

import pytest
from gunicorn.config import Config
from gunicorn.glogging import SafeAtoms
from gunicorn.workers.base import Worker
from werkzeug._internal import _log as _werkzeug_log
from werkzeug.serving import make_server

from app import create_app
from gunicorn_config import _access_path, logger_class
from private_http import TOKEN_PATH_PREFIXES, protect_request_logs
from sandbox_runtime import create_gateway
from scripts import sandbox

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("oauth_enabled", [False, True], ids=["default", "oauth"])
def test_token_route_inventory_covers_the_app_url_map(monkeypatch, oauth_enabled):
    monkeypatch.delenv("OPENLEG_OAUTH_ISSUER", raising=False)
    monkeypatch.delenv("OPENLEG_OAUTH_CLIENTS", raising=False)
    config = {"TESTING": True, "RATELIMIT_STORAGE_URI": "memory://"}
    if oauth_enabled:
        config.update(
            OAUTH_ISSUER="https://auth.example.invalid",
            OAUTH_RESOURCE="https://mcp.example.invalid/mcp",
            OAUTH_INTROSPECTION_SECRET="test-introspection-secret" * 2,
            OAUTH_DOWNSTREAM_KEY="0123456789abcdef" * 4,  # gitleaks:allow
            OAUTH_CLIENTS={},
        )
    app = create_app(config, load_environment=False, check_database=False)
    rules = list(app.url_map.iter_rules())
    assert any(rule.rule == "/oauth/authorize" for rule in rules) == oauth_enabled
    _assert_token_routes_are_inventoried(rules)


def test_token_route_inventory_covers_the_sandbox_gateway(monkeypatch, tmp_path):
    # The gateway registers its real routes without starting its PostgreSQL manager.
    monkeypatch.setattr(
        "sandbox_runtime.Villages",
        lambda *args, **kwargs: SimpleNamespace(
            max_upload_bytes=kwargs["max_upload_bytes"]
        ),
    )
    gateway = create_gateway(tmp_path)
    rules = list(gateway.url_map.iter_rules())
    assert any(rule.rule == "/sandbox/start" for rule in rules)
    _assert_token_routes_are_inventoried(rules)


def test_token_route_inventory_covers_the_sandbox_worker(monkeypatch, tmp_path):
    from sandbox_metering_fixtures import SENDER_EIC, TERRITORY

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("OPENLEG_SANDBOX_WORKER", "1")
    monkeypatch.setenv("OPENLEG_SANDBOX_DIRECTORY", str(tmp_path))
    monkeypatch.setenv("OPENLEG_SANDBOX_WORKSPACE", "test-workspace")
    monkeypatch.setenv("OPENLEG_SANDBOX_MAX_UPLOAD_BYTES", "65536")
    monkeypatch.delenv("OPENLEG_SANDBOX_RESTORE_SOURCE", raising=False)
    monkeypatch.setattr("sandbox_network.deny_internet", lambda: None)
    monkeypatch.setattr("database.init_db", lambda: True)
    monkeypatch.setattr("database.is_db_available", lambda: True)
    # Configured already, so startup does not reach for the database.
    monkeypatch.setattr(
        "database.list_sdat_sender_eics",
        lambda: [{"territory": TERRITORY, "sender_eics": [SENDER_EIC]}],
    )
    monkeypatch.setattr("sandbox_seed.seed_village", lambda db, directory: {})
    # The worker installs simulation adapters into the process-wide registry.
    import vnb_exchange

    monkeypatch.setattr(vnb_exchange, "ADAPTERS", dict(vnb_exchange.ADAPTERS))

    worker = runpy.run_path(str(ROOT / "sandbox_worker.py"))["application"]
    rules = list(worker.url_map.iter_rules())
    assert any(rule.rule == "/sandbox/metering" for rule in rules)
    _assert_token_routes_are_inventoried(rules)


def _assert_token_routes_are_inventoried(rules):
    # Match names like token, code, access_token and verification_code.
    credential_names = {"token", "code", "secret", "key", "credential"}
    missing = []
    for rule in rules:
        if any(
            name.lower().rsplit("_", 1)[-1] in credential_names
            for name in rule.arguments
        ):
            # The inventory currently models a literal prefix and one final
            # credential segment. A new route shape must extend that model.
            match = re.fullmatch(r"([^<>]*/)<[^<>]+>/?", rule.rule)
            if match is None or match[1] not in TOKEN_PATH_PREFIXES:
                missing.append(rule.rule)
    assert not missing, f"Credential routes missing from the inventory: {missing}"


def _access_record(uri, *, referer="-", location="-", status="404 Not Found", sent=123):
    path, _, query = uri.partition("?")
    config = Config()
    logger = logger_class(config)
    atoms = logger.atoms(
        SimpleNamespace(status=status, sent=sent, headers={"Location": location}),
        {"Referer": referer},
        {
            "REQUEST_METHOD": "GET",
            "RAW_URI": uri,
            "PATH_INFO": unquote(path),
            "QUERY_STRING": query,
            "SERVER_PROTOCOL": "HTTP/1.1",
            "HTTP_REFERER": referer,
        },
        timedelta(seconds=1),
    )
    # Include alternate atoms for raw paths, bare queries and redirects.
    log_format = (
        config.access_log_format
        + " %(U)s %(q)s %({raw_uri}e)s %({query_string}e)s %({referer}i)s %({location}o)s"
    )
    return log_format % SafeAtoms(atoms)


@pytest.mark.parametrize("prefix", TOKEN_PATH_PREFIXES)
def test_access_log_redacts_every_inventory_path(prefix):
    token = "synthetic-path-credential"
    path = prefix + token
    record = _access_record(
        path + "?lang=fr",
        referer="https://example.invalid" + path,
        location=path,
    )
    assert token not in record
    assert f'"GET {prefix}[redacted]?lang=fr HTTP/1.1" 404 123' in record


def test_access_log_redacts_encoded_route_with_repeated_slashes():
    token = "synthetic-path-credential"
    record = _access_record("/dashboard%2F/access//" + token)
    assert token not in record
    assert "GET /dashboard%2F/access//[redacted] HTTP/1.1" in record


@pytest.mark.parametrize(
    "parameter",
    [
        "token",
        "access_token",
        "verification_token",
        "secret",
        "code",
        "state",
        "refresh_token",
        "client_secret",
        "code_verifier",
        "id_token",
        "password",
    ],
)
def test_query_credentials_are_redacted(parameter):
    token = "synthetic-query-credential"
    # Percent-encode the first character of the name twice. Access logging
    # sees raw URLs and bare query strings before Flask parses the parameters.
    encoded_parameter = f"%25{ord(parameter[0]):02x}{parameter[1:]}"
    query = f"{encoded_parameter}={token}%26opaque={token}"
    record = _access_record(
        "/login?" + query + "&lang=fr",
        referer="https://example.invalid/callback?lang=fr&" + query,
        location="/callback?" + query,
    )
    assert token not in record
    assert f"GET /login?{encoded_parameter}=[redacted]&lang=fr HTTP/1.1" in record


def test_access_log_keeps_oauth_paths_and_query_keys():
    authorize = _access_record(
        "/oauth/authorize?code=synthetic-code&state=synthetic-state&lang=de",
        status="302 Found",
        sent=433,
    )
    callback = _access_record(
        "/oauth/callback?state=synthetic-state", status="302 Found", sent=433
    )

    assert (
        '"GET /oauth/authorize?code=[redacted]&state=[redacted]&lang=de HTTP/1.1" 302 433'
        in authorize
    )
    assert '"GET /oauth/callback?state=[redacted] HTTP/1.1" 302 433' in callback
    assert "synthetic-" not in authorize + callback


@pytest.mark.parametrize(
    "path", ["/dashboard/access/request", "/gemeinde/access/request"]
)
def test_access_log_keeps_static_access_request_routes(path):
    record = _access_record(path + "?token=synthetic-credential")

    assert f"GET {path}?token=[redacted] HTTP/1.1" in record
    assert "synthetic-credential" not in record


def test_access_log_hides_the_whole_line_for_encodings_beyond_the_cap():
    deep = "synthetic-credential"
    for _ in range(10):
        deep = deep.replace("%", "%25") if "%" in deep else "%73" + deep[1:]
    record = _access_record("/livez?note=" + deep + "%2522public-suffix")

    assert "ynthetic-credential" not in record
    assert "public-suffix" not in record


@pytest.mark.parametrize("prefix", ["/confirm/", "/utility/access/", "/unsubscribe/"])
def test_static_route_exception_is_limited_to_two_routes(prefix):
    record = _access_record(prefix + "request")

    assert f"GET {prefix}[redacted] HTTP/1.1" in record


def test_access_log_keeps_encoded_url_query_boundaries():
    record = _access_record(
        "/login",
        referer="https%3A%2F%2Fexample.invalid%2Fcallback%3Fstate%3Dsynthetic%2526credential%26lang%3Dfr",
    )

    assert "%3Fstate%3D[redacted]%26lang%3Dfr" in record
    assert "synthetic" not in record
    assert "credential" not in record


def test_python_app_redacts_werkzeug_access_records(monkeypatch, caplog):
    werkzeug_log = logging.getLogger("werkzeug")
    monkeypatch.setattr(werkzeug_log, "filters", list(werkzeug_log.filters))
    caplog.set_level(logging.INFO, logger="werkzeug")
    token = "synthetic-dev-credential"

    def serve_requests(host, _port, application, **_options):
        with make_server(host, 0, application) as server, ThreadPoolExecutor(1) as pool:
            server.timeout = 5
            for target, status in [
                (f"/confirm/{token}", 404),
                ("/livez?state=synthetic%22quoted%27credential&lang=fr", 200),
                ("/livez", 200),
            ]:
                request = pool.submit(server.handle_request)
                connection = HTTPConnection(host, server.server_port, timeout=5)
                try:
                    connection.request("GET", target)
                    response = connection.getresponse()
                    assert response.status == status
                    response.read()
                finally:
                    connection.close()
                request.result(timeout=5)

    monkeypatch.setenv("APP_BASE_URL", "http://127.0.0.1:5003")
    monkeypatch.setenv("REDIS_URL", "memory://")
    monkeypatch.setenv("FLASK_DEBUG", "0")
    monkeypatch.setattr("dotenv.load_dotenv", lambda: None)
    monkeypatch.setattr("database.is_db_available", lambda: True)
    monkeypatch.setattr("werkzeug.serving.run_simple", serve_requests)
    runpy.run_path(str(ROOT / "app.py"), run_name="__main__")

    assert token not in caplog.text
    assert "quoted" not in caplog.text
    assert "GET /confirm/[redacted] HTTP/1.1" in caplog.text
    assert "GET /livez?state=[redacted]&lang=fr HTTP/1.1" in caplog.text
    assert "GET /livez HTTP/1.1" in caplog.text


def test_sandbox_runner_redacts_werkzeug_parser_errors(monkeypatch, caplog, tmp_path):
    werkzeug_log = logging.getLogger("werkzeug")
    monkeypatch.setattr(werkzeug_log, "filters", [])
    caplog.set_level(logging.WARNING, logger="werkzeug")
    token = "synthetic-parser-credential"

    def serve_malformed_request(host, _port, application, **_options):
        with make_server(host, 0, application) as server, ThreadPoolExecutor(1) as pool:
            server.timeout = 5
            request = pool.submit(server.handle_request)
            with create_connection((host, server.server_port), timeout=5) as connection:
                connection.sendall(
                    f"GET /confirm/{token} unexpected HTTP/1.1\r\n\r\n".encode()
                )
                with connection.makefile("rb") as response:
                    assert response.readline().split()[1] == b"400"
            request.result(timeout=5)

    monkeypatch.setattr(sandbox.signal, "signal", lambda *_args: None)
    monkeypatch.setattr(
        "sandbox_runtime.Villages",
        lambda *args, **kwargs: SimpleNamespace(
            max_upload_bytes=kwargs["max_upload_bytes"], close=lambda: None
        ),
    )
    monkeypatch.setattr("werkzeug.serving.run_simple", serve_malformed_request)
    monkeypatch.setattr(
        "sys.argv", ["sandbox.py", "--directory", str(tmp_path / "sandbox")]
    )
    sandbox.main()

    assert token not in caplog.text
    assert "Bad request syntax" in caplog.text
    assert "GET /confirm/[redacted] unexpected HTTP/1.1" in caplog.text


def test_flask_exception_record_redacts_urls_throughout_traceback(monkeypatch, caplog):
    app = create_app(
        {"APP_BASE_URL": "http://localhost", "RATELIMIT_STORAGE_URI": "memory://"},
        load_environment=False,
        check_database=False,
    )

    def fail(token):
        path = f"/confirm/{token}"
        query = "/oauth/callback?state=synthetic-flask-cause"
        try:
            raise ValueError(f"Failed to parse {query}")
        except ValueError as cause:
            raise RuntimeError(f"Failed to serve {path}") from cause

    monkeypatch.setitem(app.view_functions, "main.confirm_interest", fail)
    response = app.test_client().get("/confirm/synthetic-flask-credential")
    assert response.status_code == 500
    assert "Exception on /confirm/[redacted] [GET]" in caplog.text
    assert "synthetic-flask-" not in caplog.text
    assert "in fail" in caplog.text
    assert "ValueError: Failed to parse /oauth/callback?state=[redacted]" in caplog.text
    assert "the direct cause of the following exception" in caplog.text
    assert "RuntimeError: Failed to serve /confirm/[redacted]" in caplog.text


@pytest.mark.parametrize(
    "uri",
    [
        "/confirm/synthetic-worker-credential",
        "/other?%2573tate=synthetic-worker-credential",
    ],
)
def test_gunicorn_worker_error_record_redacts_the_raw_uri(capsys, uri):
    config = Config()
    logger = logger_class(config)
    worker = SimpleNamespace(cfg=config, log=logger)
    client = Mock()
    request = SimpleNamespace(
        uri=uri, method="GET", body=None, query=uri.partition("?")[2], version=(1, 1)
    )

    def fail():
        cause_url = "/unsubscribe/synthetic-worker-cause"
        try:
            raise ValueError(f"Failed to parse {cause_url}")
        except ValueError as cause:
            raise RuntimeError(f"Failed to serve {uri}") from cause

    try:
        fail()
    except RuntimeError as error:
        Worker.handle_error(worker, request, client, ("127.0.0.1", 1234), error)

    assert client.sendall.call_args.args[0].startswith(b"HTTP/1.1 500")
    record = capsys.readouterr().err
    assert "synthetic-worker-" not in record
    sanitized_uri = uri.replace("synthetic-worker-credential", "[redacted]")
    assert f"Error handling request GET {sanitized_uri}" in record
    assert "in fail" in record
    assert "ValueError: Failed to parse /unsubscribe/[redacted]" in record
    assert "the direct cause of the following exception" in record
    assert f"RuntimeError: Failed to serve {sanitized_uri}" in record


@pytest.mark.parametrize(
    ("uri", "redacted"),
    [
        (
            "/api/v1/address/suggest?q=Bundesgasse%2012%20Bern&lang=de",
            "/api/v1/address/suggest?q=[redacted]&lang=de",
        ),
        (
            "/api/v1/address/profile?lang=de&address=Bundesgasse+12,+Bern",
            "/api/v1/address/profile?lang=de&address=[redacted]",
        ),
        (
            "/api/suggest_addresses?q=Bundesgasse%2012",
            "/api/suggest_addresses?q=[redacted]",
        ),
    ],
)
def test_access_log_redacts_address_queries(uri, redacted):
    record = _access_record(
        uri, referer="https://example.invalid" + uri, status="503 Service Unavailable"
    )
    assert "Bundesgasse" not in record
    assert f'"GET {redacted} HTTP/1.1" 503 123' in record


def test_access_log_keeps_query_values_on_other_routes():
    record = _access_record("/api/v1/municipalities?q=Baden&address=Baden")
    assert '"GET /api/v1/municipalities?q=Baden&address=Baden HTTP/1.1"' in record


@pytest.mark.parametrize(
    "uri",
    [
        "//api/v1//address/profile?address=Bundesgasse+12,+Bern&lang=de",
        "/api//suggest_addresses/?q=Bundesgasse%2012&lang=de",
    ],
)
def test_access_log_redacts_address_queries_on_repeated_slash_paths(uri):
    record = _access_record(uri, status="308 Permanent Redirect")
    assert "Bundesgasse" not in record
    assert "=[redacted]&lang=de" in record


def test_gunicorn_worker_error_redacts_address_queries_in_both_records(capsys):
    config = Config()
    config.set("accesslog", "-")
    logger = logger_class(config)
    worker = SimpleNamespace(cfg=config, log=logger)
    uri = "/api/v1/address/suggest?q=Bundesgasse%2012%20Bern&lang=de"
    request = SimpleNamespace(
        uri=uri,
        path=uri.partition("?")[0],
        method="GET",
        body=None,
        query=uri.partition("?")[2],
        version=(1, 1),
        headers=[],
        scheme="http",
    )

    def fail():
        try:
            raise ValueError(f"Failed to parse {uri}")
        except ValueError as cause:
            raise RuntimeError(f"Failed to serve {uri}") from cause

    try:
        fail()
    except RuntimeError as error:
        Worker.handle_error(worker, request, Mock(), ("127.0.0.1", 1234), error)

    captured = capsys.readouterr()
    records = captured.out + captured.err
    sanitized = "/api/v1/address/suggest?q=[redacted]&lang=de"
    assert "Bundesgasse" not in records
    # The error record cannot tell where a decoded address ends.
    assert (
        "Error handling request GET /api/v1/address/suggest?q=[redacted]\n" in records
    )
    assert "ValueError: " not in records
    assert "ValueError\n" in records
    assert "RuntimeError\n" in records
    assert f'"GET {sanitized} HTTP/1.1" 500' in records


def test_gunicorn_error_record_keeps_query_values_on_other_routes(capsys):
    logger = logger_class(Config())
    logger.error("Error handling request GET %s", "/api/v1/municipalities?q=Baden")
    assert "/api/v1/municipalities?q=Baden" in capsys.readouterr().err


def test_gunicorn_worker_error_redacts_an_absolute_form_address_target(capsys):
    config = Config()
    config.set("accesslog", "-")
    logger = logger_class(config)
    worker = SimpleNamespace(cfg=config, log=logger)
    uri = "http://example.invalid/api/v1/address/profile?address=Example+Street+1"
    request = SimpleNamespace(
        uri=uri,
        path="/api/v1/address/profile",
        method="GET",
        body=None,
        query="address=Example+Street+1",
        version=(1, 1),
        headers=[],
        scheme="http",
    )

    try:
        raise RuntimeError("worker failed")
    except RuntimeError as error:
        Worker.handle_error(worker, request, Mock(), ("127.0.0.1", 1234), error)

    captured = capsys.readouterr()
    records = captured.out + captured.err
    assert "Example" not in records
    assert "address=[redacted]" in records
    assert '" 500 ' in captured.out


def test_access_path_falls_back_to_the_raw_uri_without_a_parsed_path():
    assert (
        _access_path(
            SimpleNamespace(),
            {"RAW_URI": "http://example.invalid/api/v1/address/profile?address=x"},
        )
        == "/api/v1/address/profile"
    )


def test_address_record_drops_decoded_address_from_message_and_traceback(caplog):
    logger = logging.getLogger("test.private_http.decoded_address")
    protect_request_logs(logger.name)
    decoded = "/api/v1/address/profile?address=Example Street 1"
    parse_error = f"Failed to parse {decoded}\nsecond line Street 1"
    try:
        try:
            raise ValueError(parse_error)
        except ValueError as cause:
            raise RuntimeError(f"Failed to serve {decoded}") from cause
    except RuntimeError:
        with caplog.at_level(logging.ERROR, logger=logger.name):
            logger.exception("Error handling request GET %s", decoded)

    text = caplog.text
    assert "Street" not in text
    assert "Example" not in text
    assert (
        "Error handling request GET /api/v1/address/profile?address=[redacted]" in text
    )
    assert "ValueError\n" in text
    assert "RuntimeError\n" in text or text.rstrip().endswith("RuntimeError")
    assert "the direct cause of the following exception" in text
    assert "in test_address_record_drops_decoded_address" in text


def test_access_path_raw_uri_fallback_keeps_a_double_slash_path():
    assert (
        _access_path(
            SimpleNamespace(),
            {"RAW_URI": "//api/v1/address/profile?address=Example+Street+1"},
        )
        == "//api/v1/address/profile"
    )


def test_address_record_drops_exception_group_child_messages(caplog):
    logger = logging.getLogger("test.private_http.address_group")
    protect_request_logs(logger.name)
    decoded = "/api/v1/address/profile?address=Example Street 1"
    try:
        raise ExceptionGroup(
            f"Failed to serve {decoded}", [ValueError("Example Street 1")]
        )
    except ExceptionGroup:
        with caplog.at_level(logging.ERROR, logger=logger.name):
            logger.exception("Error handling request GET %s", decoded)

    text = caplog.text
    assert "Street" not in text
    assert "Example" not in text
    assert "ExceptionGroup" in text
    assert "ValueError" in text


def test_address_record_redacts_a_decoded_value_that_looks_like_a_protocol(caplog):
    logger = logging.getLogger("test.private_http.protocol_address")
    protect_request_logs(logger.name)
    decoded = "/api/v1/address/profile?address=Example HTTP/1 Street 1"
    with caplog.at_level(logging.ERROR, logger=logger.name):
        logger.error("Error handling request GET %s", decoded)

    assert "Street" not in caplog.text
    assert "address=[redacted]" in caplog.text


@pytest.fixture
def werkzeug_records(monkeypatch, caplog):
    werkzeug_log = logging.getLogger("werkzeug")
    monkeypatch.setattr(werkzeug_log, "filters", [])
    protect_request_logs("werkzeug")
    caplog.set_level(logging.INFO, logger="werkzeug")
    return caplog


def _werkzeug_access_line(request_line, status, size):
    # The development server's request handler logs every response this way.
    _werkzeug_log(
        "info",
        '127.0.0.1 - - [11/Dec/2026 20:00:00] "%s" %s %s',
        request_line,
        status,
        size,
    )


@pytest.mark.parametrize(
    ("request_line", "status", "protocol"),
    [
        (
            "GET /api/v1/address/profile?address=Example Street 1 HTTP/1.1",
            "200",
            "HTTP/1.1",
        ),
        (
            "GET /api/v1/address/profile?address=Example HTTP/1.1 HTTP/1.1",
            "200",
            "HTTP/1.1",
        ),
        (
            "\x1b[33mGET /api/v1/address/suggest?q=Example Street 1 HTTP/1.1\x1b[0m",
            "404",
            "HTTP/1.1",
        ),
    ],
)
def test_development_access_line_keeps_protocol_status_and_size(
    werkzeug_records, request_line, status, protocol
):
    _werkzeug_access_line(request_line, status, 512)

    assert "Example" not in werkzeug_records.text
    assert "Street" not in werkzeug_records.text
    assert f"=[redacted] {protocol}" in werkzeug_records.text
    assert f'" {status} 512' in werkzeug_records.text


@pytest.mark.parametrize(
    "request_line",
    [
        "GET /api/v1/address/suggest?q=Example Street 1",
        "GET /api/v1/address/suggest?q=Example Street HTTP/1.1",
        "GET /api/v1/address/suggest?q=Example Street HTTP/11",
        "GET /api/v1/address/suggest?q=Example Street HTTP/1.01",
        "GET /api/v1/address/suggest?q=Example Street HTTP/1.\u0661",
    ],
)
def test_development_access_line_without_a_valid_version_redacts_to_its_end(
    werkzeug_records, request_line
):
    _werkzeug_access_line(request_line, "400", "-")

    assert "Example" not in werkzeug_records.text
    assert "HTTP/1" not in werkzeug_records.text
    assert '"GET /api/v1/address/suggest?q=[redacted]" 400 -' in werkzeug_records.text


def test_development_access_line_from_a_scoped_ipv6_client(werkzeug_records):
    _werkzeug_log(
        "info",
        'fe80::1%%eth0 - - [11/Dec/2026 20:00:00] "%s" %s %s',
        "GET /api/v1/address/suggest?q=Example Street 1 HTTP/1.1",
        "200",
        512,
    )

    assert "Example" not in werkzeug_records.text
    assert '?q=[redacted] HTTP/1.1" 200 512' in werkzeug_records.text


@pytest.mark.parametrize(
    ("template", "args"),
    [
        ('"%s" %s %s', ("GET /api/v1/address/suggest?q=", "8952", "1")),
        ('"%s" %s %s', ("GET /api/v1/address/suggest?q=Example", "200", "512")),
        ("GET /api/v1/address/suggest?%%71=%s", ("Example Street",)),
        ("GET /api/v1/address/profile?%%61ddress=%s", ("Example Street",)),
        ("GET /api/v1/address/suggest?%%2571=%s", ("Example Street",)),
        (
            'x - - [t] "GET /api/v1/address/suggest?%%71=ExampleStreet%s" %s %s',
            (" HTTP/1.1", "200", "512"),
        ),
    ],
)
def test_other_address_records_are_redacted_whole(caplog, template, args):
    logger = logging.getLogger("test.private_http.other_address_record")
    protect_request_logs(logger.name)
    with caplog.at_level(logging.INFO, logger=logger.name):
        logger.info(template, *args)

    assert "8952" not in caplog.text
    assert "Example" not in caplog.text
    assert "Street" not in caplog.text
    assert "[redacted]" in caplog.text


def test_an_unchanged_address_record_keeps_its_template_and_arguments(caplog):
    logger = logging.getLogger("test.private_http.unchanged_address_record")
    protect_request_logs(logger.name)
    with caplog.at_level(logging.INFO, logger=logger.name):
        logger.info("Seen %s", "/api/v1/address/profile")

    (record,) = caplog.records
    assert (record.msg, record.args) == ("Seen %s", ("/api/v1/address/profile",))


def test_address_with_a_line_break_is_redacted_to_the_end_of_the_record(caplog):
    logger = logging.getLogger("test.private_http.multiline_address")
    protect_request_logs(logger.name)
    with caplog.at_level(logging.ERROR, logger=logger.name):
        logger.error(
            "Error handling request GET %s",
            "/api/v1/address/suggest?q=Example\nStreet 1",
        )

    assert "Example" not in caplog.text
    assert "Street" not in caplog.text
    assert "q=[redacted]" in caplog.text


@pytest.mark.parametrize(
    "message",
    ["Bad request version ('Bern')", "Invalid HTTP version (Bern)"],
)
def test_development_bad_version_record_hides_the_last_request_word(
    werkzeug_records, message
):
    _werkzeug_log(
        "error",
        "127.0.0.1 - - [11/Dec/2026 20:00:00] code %d, message %s",
        400,
        message,
    )

    assert "Bern" not in werkzeug_records.text
    assert "version ([redacted])" in werkzeug_records.text


@pytest.mark.parametrize("separator", ["\n", " "])
def test_credential_redaction_does_not_hide_a_following_address(caplog, separator):
    logger = logging.getLogger("test.private_http.credential_then_address")
    protect_request_logs(logger.name)
    target = f"/api/v1/address/suggest?x=/confirm/fake&q=Example{separator}Street 1"
    with caplog.at_level(logging.ERROR, logger=logger.name):
        logger.error("Error handling request GET %s", target)

    assert "Example" not in caplog.text
    assert "Street" not in caplog.text


def test_development_access_line_with_a_credential_before_the_address(
    werkzeug_records,
):
    _werkzeug_access_line(
        "GET /api/v1/address/suggest?x=/confirm/fake&q=Example Street 1 HTTP/1.1",
        "200",
        512,
    )

    assert "Example" not in werkzeug_records.text
    assert "Street" not in werkzeug_records.text


def test_bad_version_text_inside_an_address_does_not_hide_the_address(
    werkzeug_records,
):
    _werkzeug_access_line(
        "GET /api/v1/address/suggest?x=Bad request version (&q=Example) Street 1"
        " HTTP/1.1",
        "400",
        "-",
    )

    assert "Example" not in werkzeug_records.text
    assert "Street" not in werkzeug_records.text


@pytest.mark.parametrize(
    "request_line",
    [
        "GET /api/v1/address/suggest?q=Example Bern",
        "GET /api/v1/address/suggest?q=Example Street Bern",
        "GET /api/v1/address/suggest?x=/confirm/fake&q=Example Street Bern HTTP/1.1",
        "GET /api/v1/address/suggest?x=Bad request version (&q=Example) Bern HTTP/1.1",
        "GET /api/v1/address/suggest?q=Example%20Bern HTTP/1.1",
    ],
)
def test_live_development_server_keeps_addresses_out_of_every_record(
    werkzeug_records, request_line
):
    def application(_environ, start_response):
        start_response("200 OK", [("Content-Length", "0")])
        return [b""]

    with (
        make_server("127.0.0.1", 0, application) as server,
        ThreadPoolExecutor(1) as pool,
    ):
        server.timeout = 5
        request = pool.submit(server.handle_request)
        with create_connection(("127.0.0.1", server.server_port), timeout=5) as sock:
            sock.sendall(f"{request_line}\r\n\r\n".encode())
            with sock.makefile("rb") as response:
                response.readline()
        request.result(timeout=5)

    assert werkzeug_records.records
    assert "Example" not in werkzeug_records.text
    assert "Bern" not in werkzeug_records.text


def test_access_log_redacts_an_address_url_in_the_referer_of_another_route():
    record = _access_record(
        "/livez?q=Baden",
        referer="https://example.invalid/api/v1/address/profile?address=Example+Street+1",
        status="200 OK",
    )

    assert "Example" not in record
    assert "/api/v1/address/profile?address=[redacted]" in record
    assert '"GET /livez?q=Baden HTTP/1.1" 200 123' in record


def test_a_long_slash_run_is_scanned_in_linear_time():
    import time

    from private_http import mentions_address_route

    text = "/a" + "/" * 32768 + "x"
    start = time.perf_counter()
    assert not mentions_address_route(text)
    assert time.perf_counter() - start < 0.2
    assert mentions_address_route("//api//v1/address/profile?address=x")


def test_access_log_redacts_a_decoded_address_with_spaces_in_a_referer():
    record = _access_record(
        "/livez",
        referer="https://example.invalid/api/v1/address/profile?address=Example Street 1",
        status="200 OK",
    )

    assert "Example" not in record
    assert "Street" not in record
