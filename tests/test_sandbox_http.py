# SPDX-License-Identifier: AGPL-3.0-or-later
"""Drive independent disposable villages through their HTTP entry point."""

import os
import re
import signal
import socket
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier, Event
from uuid import uuid4

import psycopg2
import pytest
from psycopg2 import sql
from psycopg2.extensions import make_dsn

from sandbox_metering_fixtures import RECEIVER_EIC
from sandbox_seed import SEED_VERSION
from tests import golden_village


@pytest.fixture
def village(tmp_path, request, monkeypatch):
    """A gateway whose first villages are copies; see tests/golden_village.py."""
    from sandbox_runtime import create_gateway

    postgres_bin = os.environ.get(
        "OPENLEG_SANDBOX_POSTGRES_BIN", "/usr/lib/postgresql/16/bin"
    )
    if not (Path(postgres_bin) / "initdb").is_file():
        pytest.skip("requires local PostgreSQL 16 binaries")
    if request.node.get_closest_marker("fresh_village") is None:
        golden_village.install(monkeypatch, postgres_bin)
    gateway = create_gateway(
        tmp_path / "villages",
        postgres_bin=postgres_bin,
        max_workspaces=2,
        **getattr(request, "param", {}),
    )
    gateway.config["TESTING"] = True
    try:
        yield gateway
    finally:
        gateway.extensions["villages"].close()


def _csrf(response):
    return re.search(r'name="csrf_token" value="([^"]+)"', response.text).group(1)


def _path(client, path):
    """Use the generation URL received from entry, as a browser link would."""
    return client.village_prefix + path


def _enter(client):
    page = client.get("/sandbox")
    assert page.status_code == 200
    assert re.search(r"<title>[^<]+</title>", page.text)
    response = client.post(
        "/sandbox/start", data={"csrf_token": _csrf(page), "persona": "resident"}
    )
    assert response.status_code == 302
    client.village_prefix = response.location.removesuffix("/sandbox/enter")
    assert re.fullmatch(r"/v/[a-f0-9]{32}", client.village_prefix)
    dashboard = client.get(response.location, follow_redirects=True)
    assert dashboard.status_code == 200
    assert "Sonnwil" in dashboard.text
    assert "Simulation" in dashboard.text
    return dashboard


def test_gateway_restricts_objects_base_urls_forms_and_framing(village):
    page = village.test_client().get("/sandbox")
    assert page.status_code == 200
    assert page.content_security_policy.object_src == "'none'"
    assert page.content_security_policy.base_uri == "'self'"
    assert page.content_security_policy.form_action == "'self'"
    assert page.content_security_policy.frame_ancestors == "'none'"
    assert page.headers["X-Frame-Options"] == "DENY"


@pytest.mark.integration
@pytest.mark.fresh_village
def test_gateway_and_product_worker_use_same_origin_styles(village):
    from sandbox_runtime import UnixConnection

    client = village.test_client()
    gateway_response = _enter(client)
    identifier = client.village_prefix.rsplit("/", 1)[1]
    workspace = village.extensions["villages"].workspaces[identifier]
    with UnixConnection(workspace["socket"]) as connection:
        connection.request("GET", "/login")
        worker_response = connection.getresponse()
        assert worker_response.status == 200
        worker_csp = worker_response.getheader("Content-Security-Policy")

    for csp in (gateway_response.headers["Content-Security-Policy"], worker_csp):
        assert ["style-src", "'self'"] in [
            directive.split() for directive in csp.split(";")
        ]


@pytest.mark.integration
@pytest.mark.parametrize(
    ("delay", "budget", "expected_status"),
    [(31, None, 200), (0.2, 0.1, 503)],
    ids=["legitimate-delayed-response", "bounded-stalled-upstream"],
)
def test_gateway_delivers_a_worker_response_after_the_old_thirty_second_limit(
    village, tmp_path, monkeypatch, delay, budget, expected_status
):
    """Deliver a slow result while keeping a stalled peer bounded and private."""
    from sandbox_runtime import WORKER_TIMEOUT_SECONDS

    client = village.test_client()
    _enter(client)
    manager = village.extensions["villages"]
    workspace = manager.workspaces[client.village_prefix.split("/")[-1]]
    original_socket = workspace["socket"]
    delayed_socket = tmp_path / "delayed.sock"
    if budget is not None:
        monkeypatch.setattr("sandbox_runtime.WORKER_TIMEOUT_SECONDS", budget)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
        listener.settimeout(5)
        listener.bind(str(delayed_socket))
        listener.listen(1)

        def respond_after_monthly_import():
            """Return one complete HTTP result after the controlled work delay."""
            with listener.accept()[0] as channel:
                channel.recv(65536)
                time.sleep(delay)
                try:
                    channel.sendall(
                        b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                        b"Content-Length: 18\r\nConnection: close\r\n\r\n"
                        b'{"imported":true}\n'
                    )
                except BrokenPipeError:
                    pass  # The old gateway closes before the legitimate result.

        workspace["socket"] = delayed_socket
        try:
            with ThreadPoolExecutor(max_workers=1) as executor:
                upstream = executor.submit(respond_after_monthly_import)
                response = client.get(_path(client, "/sandbox/metering"))
                upstream.result(timeout=35)
        finally:
            workspace["socket"] = original_socket
            if budget is not None:
                monkeypatch.setattr(
                    "sandbox_runtime.WORKER_TIMEOUT_SECONDS", WORKER_TIMEOUT_SECONDS
                )
    assert response.status_code == expected_status
    if expected_status == 200:
        assert response.json == {"imported": True}
    else:
        assert "Das Demodorf ist nicht verfügbar" in response.text
        assert response.headers["Cache-Control"] == "no-store"
    assert client.get(_path(client, "/dashboard/export")).status_code == 200


@pytest.mark.integration
def test_two_visitors_get_independent_writable_villages(village):
    first, second = village.test_client(), village.test_client()
    first_page = _enter(first)
    second_page = _enter(second)
    simultaneous = Barrier(2)

    def save(client, page, consumption):
        simultaneous.wait(timeout=5)
        return client.post(
            _path(client, "/dashboard/profile"),
            data={
                "csrf_token": _csrf(page),
                "annual_consumption_kwh": consumption,
                "potential_pv_kwp": "8",
                "share_with_neighbors": "on",
            },
        ).status_code

    with ThreadPoolExecutor(max_workers=2) as executor:
        writes = [
            executor.submit(save, first, first_page, "7200"),
            executor.submit(save, second, second_page, "5800"),
        ]
        assert [write.result(timeout=10) for write in writes] == [302, 302]
    assert (
        first.get(_path(first, "/dashboard/export")).json["annual_consumption_kwh"]
        == 7200
    )
    assert (
        second.get(_path(second, "/dashboard/export")).json["annual_consumption_kwh"]
        == 5800
    )
    assert "7200" in first.get(_path(first, "/dashboard")).text
    assert first.get(_path(first, "/dashboard")).headers["Cache-Control"] == "no-store"

    # The worker cookie alone cannot authenticate in a different village.
    cookie = first.get_cookie("openleg_product", path=first.village_prefix)
    assert cookie is not None
    second.set_cookie("openleg_product", cookie.value, path=second.village_prefix)
    assert second.get(_path(second, "/dashboard/export")).status_code == 401

    # Capacity is bounded and an unowned worker path is never an alternate login.
    third = village.test_client()
    page = third.get("/sandbox")
    assert (
        third.post(
            "/sandbox/start", data={"csrf_token": _csrf(page), "persona": "resident"}
        ).status_code
        == 503
    )
    assert third.get("/dashboard?workspace=resident").status_code == 303


@pytest.mark.integration
def test_access_email_is_delivered_only_to_the_visitors_simulated_inbox(village):
    first, second = village.test_client(), village.test_client()
    first_page = _enter(first)
    _enter(second)
    assert (
        "sonnwil-resident@example.org" in first.get(_path(first, "/sandbox/home")).text
    )
    assert (
        first.post(
            _path(first, "/dashboard/logout"), data={"csrf_token": _csrf(first_page)}
        ).status_code
        == 302
    )
    home = first.get(_path(first, "/sandbox/home"))
    assert "Sie sind als erfundener Haushalt" not in home.text
    assert "abgemeldet" in home.text
    assert re.search(r"<title>[^<]+</title>", home.text)
    response = first.post(
        _path(first, "/dashboard/access/request"),
        data={"email": "sonnwil-resident@example.org"},
    )
    assert response.status_code == 200
    inbox = first.get(_path(first, "/sandbox/inbox"))
    assert inbox.status_code == 200
    assert "sonnwil-resident@example.org" in inbox.text
    link = re.search(
        r'href="(' + first.village_prefix + r'/dashboard/access/[^"?]+)', inbox.text
    ).group(1)
    assert link not in second.get(_path(second, "/sandbox/inbox")).text
    assert second.get(link).status_code == 410
    assert second.get(
        link.replace(first.village_prefix, second.village_prefix)
    ).location.endswith("access=invalid")
    assert first.get(_path(first, "/dashboard/export")).status_code == 401
    assert first.get(link).location == _path(first, "/dashboard")
    assert (
        first.get(_path(first, "/dashboard/export")).json["building_id"]
        == "sonnwil-resident"
    )
    assert first.get(link).location.endswith("access=invalid")


@pytest.mark.integration
def test_gateway_preserves_raw_query_bytes_and_existing_percent_escapes(village):
    client = village.test_client()
    _enter(client)
    response = client.get(
        _path(client, "/dashboard"),
        environ_overrides={"QUERY_STRING": "q=Caf\xc3\xa9&escaped=%C3%A9&lang=de-CH"},
    )
    assert response.status_code == 200
    assert "q=Caf%C3%A9" in response.text
    assert "escaped=%C3%A9" in response.text
    assert "%25C3" not in response.text


@pytest.mark.integration
def test_captured_login_labels_the_authenticated_household(village):
    client = village.test_client()
    page = _enter(client)
    assert (
        client.post(
            _path(client, "/dashboard/logout"), data={"csrf_token": _csrf(page)}
        ).status_code
        == 302
    )
    assert (
        client.post(
            _path(client, "/dashboard/access/request"),
            data={"email": "sonnwil-producer@example.org"},
        ).status_code
        == 200
    )
    inbox = client.get(_path(client, "/sandbox/inbox"))
    link = re.search(
        r'href="(' + client.village_prefix + r'/dashboard/access/[^"?]+)', inbox.text
    ).group(1)
    assert client.get(link).location == _path(client, "/dashboard")
    dashboard = client.get(_path(client, "/dashboard"))
    banner = re.search(
        r'<aside aria-label="Simulation".*?</aside>', dashboard.text, re.DOTALL
    ).group(0)
    assert "Musterweg 2" in banner
    assert "sonnwil-producer@example.org" in banner
    assert "Musterweg 1" not in banner
    home = client.get(_path(client, "/sandbox/home"))
    assert "Musterweg 2" in home.text
    assert "sonnwil-resident@example.org" not in home.text
    assert (
        client.post(
            _path(client, "/dashboard/logout"), data={"csrf_token": _csrf(dashboard)}
        ).status_code
        == 302
    )
    banner = re.search(
        r'<aside aria-label="Simulation".*?</aside>',
        client.get(_path(client, "/sandbox/home")).text,
        re.DOTALL,
    ).group(0)
    assert "Musterweg 2" not in banner
    assert "sonnwil-producer@example.org" not in banner


@pytest.mark.integration
def test_postgres_stop_timeout_keeps_the_cluster_available_for_cleanup_retry(
    village, tmp_path, monkeypatch
):
    import sandbox_runtime

    manager = village.extensions["villages"]
    postgres = manager.postgres
    original_bin = postgres.bin
    fake_bin = tmp_path / "stalled-control"
    fake_bin.mkdir()
    command = fake_bin / "pg_ctl"
    command.write_text(f"#!{sys.executable}\nimport time; time.sleep(60)\n")
    command.chmod(0o700)
    monkeypatch.setattr(
        sandbox_runtime, "POSTGRES_CONTROL_TIMEOUT_SECONDS", 0.1, raising=False
    )

    def failed_deadline(*_args):
        pytest.fail("scratch shutdown remained blocked by a stalled pg_ctl")

    old_handler = signal.signal(signal.SIGALRM, failed_deadline)
    signal.alarm(3)
    try:
        postgres.bin = fake_bin
        with pytest.raises(subprocess.TimeoutExpired):
            manager.close()
        assert not manager.closed
        assert postgres.directory.exists()
        with (
            psycopg2.connect(postgres.dsn) as connection,
            connection.cursor() as cursor,
        ):
            cursor.execute("SELECT 1")
            assert cursor.fetchone() == (1,)
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, old_handler)
        postgres.bin = original_bin
    monkeypatch.undo()
    manager.close()
    assert not postgres.directory.exists()


@pytest.mark.integration
def test_gateway_rejects_untrusted_host_and_cross_site_start(village):
    client = village.test_client()
    assert (
        client.get("/sandbox", headers={"Host": "untrusted.example.org"}).status_code
        == 400
    )
    assert (
        client.post("/sandbox/start", data={"persona": "resident"}).status_code == 400
    )


@pytest.mark.integration
def test_french_entry_keeps_the_selected_language_when_entering_the_village(village):
    client = village.test_client()
    page = client.get("/sandbox?lang=fr-CH")
    assert "Votre village de démonstration" in page.text
    response = client.post(
        "/sandbox/start",
        data={"csrf_token": _csrf(page), "persona": "resident"},
        follow_redirects=True,
    )
    assert response.status_code == 200
    assert '<html lang="fr-CH">' in response.text
    assert "Village de démonstration" in response.text


@pytest.mark.fresh_village
@pytest.mark.integration
@pytest.mark.parametrize("village", [{"site_release_enabled": True}], indirect=True)
@pytest.mark.parametrize("language", ["en", "it-CH"])
def test_release_languages_survive_entry_management_and_reset(village, language):
    client = village.test_client()
    page = client.get("/sandbox?lang=" + language)
    assert f'<html lang="{language}"' in page.text
    assert 'data-site-release="true"' in page.text and "data-language-menu" in page.text
    response = client.post(
        "/sandbox/start", data={"csrf_token": _csrf(page), "persona": "resident"}
    )
    prefix = response.location.removesuffix("/sandbox/enter")
    entered = client.get(response.location, follow_redirects=True)
    assert entered.status_code == 200 and f'<html lang="{language}"' in entered.text
    assert client.get(prefix + "/dashboard").headers["Content-Language"] == language
    selected = "it-CH" if language == "en" else "en"
    management = client.get(prefix + "/sandbox/manage?lang=" + selected)
    assert f'<html lang="{selected}"' in management.text
    assert "data-language-menu" in management.text
    home = client.get(prefix + "/sandbox/home?lang=" + selected)
    assert home.headers["Content-Language"] == selected
    reset = client.post(
        prefix + "/sandbox/reset",
        data={
            "csrf_token": _csrf(management),
            "confirm": "reset",
            "seed_version": SEED_VERSION,
        },
    )
    replacement = client.get(reset.location, follow_redirects=True)
    assert (
        replacement.status_code == 200
        and f'<html lang="{selected}"' in replacement.text
    )


@pytest.mark.fresh_village
@pytest.mark.integration
@pytest.mark.parametrize(
    "village", [{"origin": "https://sandbox.example.org"}], indirect=True
)
def test_https_gateway_enters_a_village_without_internal_redirects(village):
    client = village.test_client()
    origin = "https://sandbox.example.org"
    page = client.get("/sandbox", base_url=origin)
    response = client.post(
        "/sandbox/start",
        base_url=origin,
        data={"csrf_token": _csrf(page), "persona": "resident"},
        follow_redirects=True,
    )
    assert response.status_code == 200
    assert "Simulation · Sonnwil" in response.text
    assert client.get_cookie(
        "openleg_product",
        domain="sandbox.example.org",
        path="/v/" + response.request.path.split("/")[2],
    ).secure


@pytest.mark.integration
@pytest.mark.fresh_village
def test_restarting_a_product_worker_keeps_the_visitors_consent_choices(village):
    client = village.test_client()
    page = _enter(client)
    response = client.post(
        _path(client, "/dashboard/profile"),
        data={
            "csrf_token": _csrf(page),
            "annual_consumption_kwh": "7200",
            "share_with_utility": "on",
        },
    )
    assert response.status_code == 302
    with client.session_transaction() as state:
        identifier = state["workspace"]
    master = village.extensions["villages"].workspaces[identifier]["process"]
    children = Path(f"/proc/{master.pid}/task/{master.pid}/children")
    original_children = set(children.read_text().split())
    master.send_signal(signal.SIGHUP)
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        current_children = set(children.read_text().split())
        if current_children and not current_children.intersection(original_children):
            break
        time.sleep(0.05)
    else:
        pytest.fail("product worker did not restart")
    profile = client.get(_path(client, "/dashboard/export")).json
    assert profile["annual_consumption_kwh"] == 7200
    assert profile["share_with_neighbors"] is False
    assert profile["share_with_utility"] is True


@pytest.mark.fresh_village
@pytest.mark.integration
@pytest.mark.parametrize("village", [{"max_upload_bytes": 65536}], indirect=True)
def test_configured_upload_bound_is_enforced_before_forwarding_to_a_worker(village):
    client = village.test_client()
    _enter(client)
    response = client.post(_path(client, "/dashboard/profile"), data=b"x" * 65537)
    assert response.status_code == 413
    assert (
        client.get(_path(client, "/dashboard/export")).json["annual_consumption_kwh"]
        == 4500
    )


@pytest.mark.integration
def test_worker_requires_explicit_mode_even_with_an_otherwise_valid_workspace(
    village, tmp_path
):
    postgres = village.extensions["villages"].postgres
    name = "ols_probe_" + uuid4().hex
    connection = psycopg2.connect(postgres.dsn)
    connection.autocommit = True
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                sql.SQL("CREATE DATABASE {} OWNER sandbox_admin").format(
                    sql.Identifier(name)
                )
            )
    finally:
        connection.close()
    directory = tmp_path / "probe"
    directory.mkdir(mode=0o700)
    settings = {
        "PYTHONPATH": str(Path(__file__).resolve().parents[1]),
        "DATABASE_URL": make_dsn(postgres.dsn, dbname=name),
        "OPENLEG_SANDBOX_DIRECTORY": str(directory),
        "OPENLEG_SANDBOX_WORKSPACE": uuid4().hex,
        "OPENLEG_SANDBOX_MAX_UPLOAD_BYTES": "65536",
        "SECRET_KEY": "synthetic-probe-session-key",
        "APP_BASE_URL": "http://localhost",
        "PUBLIC_SITE_URL": "http://localhost",
        "REDIS_URL": "memory://",
        "DB_POOL_MIN": "1",
        "DB_POOL_MAX": "2",
        "SDAT_E66_RECEIVER_EIC": RECEIVER_EIC,
    }
    enabled = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sandbox_worker; import socket; socket.socket(socket.AF_INET, socket.SOCK_STREAM)",
        ],
        cwd=directory,
        env={**settings, "OPENLEG_SANDBOX_WORKER": "1"},
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert enabled.returncode != 0
    assert "PermissionError" in enabled.stderr
    for mode in (None, "0"):
        environment = (
            settings if mode is None else {**settings, "OPENLEG_SANDBOX_WORKER": mode}
        )
        disabled = subprocess.run(
            [sys.executable, "-c", "import sandbox_worker"],
            cwd=directory,
            env=environment,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert disabled.returncode != 0


@pytest.mark.integration
def test_workspace_database_roles_cannot_connect_to_another_village(village):
    _enter(village.test_client())
    _enter(village.test_client())
    manager = village.extensions["villages"]
    names = [workspace["name"] for workspace in manager.workspaces.values()]
    with (
        psycopg2.connect(manager.postgres.dsn) as connection,
        connection.cursor() as cursor,
    ):
        for owner in names:
            cursor.execute(
                "SELECT rolsuper, rolcreatedb, rolcreaterole FROM pg_roles WHERE rolname = %s",
                (owner,),
            )
            assert cursor.fetchone() == (False, False, False)
            for database_name in [*names, "postgres", "template1"]:
                cursor.execute(
                    "SELECT has_database_privilege(%s, %s, 'CONNECT')",
                    (owner, database_name),
                )
                assert cursor.fetchone()[0] is (owner == database_name)


@pytest.mark.integration
def test_provisioning_a_new_village_does_not_block_active_visitors(
    village, monkeypatch
):
    first, second = village.test_client(), village.test_client()
    _enter(first)
    page = second.get("/sandbox")
    provisioning, release = Event(), Event()
    original = subprocess.Popen

    def pause_worker(*args, **kwargs):
        process = original(*args, **kwargs)
        if "sandbox_worker:application" in args[0]:
            provisioning.set()
            assert release.wait(timeout=10)
        return process

    monkeypatch.setattr("sandbox_runtime.subprocess.Popen", pause_worker)
    with ThreadPoolExecutor(max_workers=2) as executor:
        startup = executor.submit(
            second.post,
            "/sandbox/start",
            data={"csrf_token": _csrf(page), "persona": "resident"},
        )
        try:
            assert provisioning.wait(timeout=10)
            active = executor.submit(first.get, _path(first, "/dashboard/export"))
            assert active.result(timeout=2).json["annual_consumption_kwh"] == 4500
        finally:
            release.set()
        assert startup.result(timeout=30).status_code == 302


@pytest.mark.integration
def test_duplicate_start_for_one_visitor_reserves_one_workspace(village):
    first = village.test_client()
    page = first.get("/sandbox")
    cookie = first.get_cookie("openleg_sandbox")
    duplicate = village.test_client()
    duplicate.set_cookie("openleg_sandbox", cookie.value)
    simultaneous = Barrier(2)

    def start(client):
        simultaneous.wait(timeout=5)
        return client.post(
            "/sandbox/start", data={"csrf_token": _csrf(page), "persona": "resident"}
        )

    with ThreadPoolExecutor(max_workers=2) as executor:
        responses = list(executor.map(start, (first, duplicate)))
    assert [r.status_code for r in responses] == [302, 302]
    assert len(village.extensions["villages"].workspaces) == 1
    with first.session_transaction() as a, duplicate.session_transaction() as b:
        assert a["workspace"] == b["workspace"]


@pytest.mark.integration
def test_duplicate_start_waits_for_a_legitimate_slow_worker(village, monkeypatch):
    """Concurrent starts reuse one allocation even beyond the old wait limit."""
    first = village.test_client()
    page = first.get("/sandbox")
    duplicate = village.test_client()
    duplicate.set_cookie("openleg_sandbox", first.get_cookie("openleg_sandbox").value)
    provisioning, release = Event(), Event()
    original = subprocess.Popen

    def pause_worker(*args, **kwargs):
        """Hold the started worker until both owner requests are waiting."""
        process = original(*args, **kwargs)
        if "sandbox_worker:application" in args[0]:
            provisioning.set()
            assert release.wait(timeout=50)
        return process

    monkeypatch.setattr("sandbox_runtime.subprocess.Popen", pause_worker)
    with ThreadPoolExecutor(max_workers=2) as executor:
        startup = executor.submit(
            first.post,
            "/sandbox/start",
            data={"csrf_token": _csrf(page), "persona": "resident"},
        )
        try:
            assert provisioning.wait(timeout=10)
            repeated = executor.submit(
                duplicate.post,
                "/sandbox/start",
                data={"csrf_token": _csrf(page), "persona": "resident"},
            )
            time.sleep(36)
        finally:
            release.set()
        assert startup.result(timeout=15).status_code == 302
        assert repeated.result(timeout=15).status_code == 302
    assert len(village.extensions["villages"].workspaces) == 1
    with first.session_transaction() as a, duplicate.session_transaction() as b:
        assert a["workspace"] == b["workspace"]


@pytest.mark.integration
def test_shutdown_cleans_every_worker_when_scratch_postgres_is_unavailable(village):
    _enter(village.test_client())
    _enter(village.test_client())
    manager = village.extensions["villages"]
    workspaces = list(manager.workspaces.values())
    manager.postgres.close()
    try:
        manager.close()
        assert all(workspace["process"].poll() is not None for workspace in workspaces)
        assert all(not workspace["directory"].exists() for workspace in workspaces)
        assert not manager.postgres.directory.exists()
        manager.close()
    finally:
        # A failing shutdown regression must not leave test-owned children alive.
        for workspace in workspaces:
            process = workspace["process"]
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait(timeout=5)


@pytest.mark.integration
def test_proxy_preserves_encoded_path_characters(village):
    client = village.test_client()
    _enter(client)
    for path in (
        "/missing%20page",
        "/dashboard%3Fquery",
        "/dashboard%23fragment",
        "/%C3%BCbung",
    ):
        assert client.get(_path(client, path)).status_code == 404


@pytest.mark.fresh_village
@pytest.mark.integration
def test_postgres_setup_failure_stops_the_cluster_it_started(
    village, tmp_path, monkeypatch
):
    import tempfile

    from sandbox_runtime import LocalPostgres

    binary = village.extensions["villages"].postgres.bin
    directory = tmp_path / "failed-start"

    def refuse(*args, **kwargs):
        raise psycopg2.OperationalError("deliberate setup connection failure")

    with tempfile.TemporaryDirectory(prefix="ols-pg-failure-") as transport:
        try:
            with monkeypatch.context() as patch:
                patch.setattr("sandbox_runtime.psycopg2.connect", refuse)
                with pytest.raises(psycopg2.OperationalError):
                    LocalPostgres(directory, Path(transport) / "socket", binary)
            assert not (directory / "data/postmaster.pid").exists()
        finally:
            if (directory / "data/postmaster.pid").exists():
                subprocess.run(
                    [
                        str(binary / "pg_ctl"),
                        "-D",
                        str(directory / "data"),
                        "stop",
                        "-m",
                        "immediate",
                        "-w",
                    ],
                    check=True,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )


@pytest.mark.integration
@pytest.mark.fresh_village
def test_worker_tempfiles_stay_inside_the_disposable_workspace(village, monkeypatch):
    environment = {}
    original = subprocess.Popen

    def launch(*args, **kwargs):
        if "sandbox_worker:application" in args[0]:
            environment.update(kwargs["env"])
        return original(*args, **kwargs)

    monkeypatch.setattr("sandbox_runtime.subprocess.Popen", launch)
    client = village.test_client()
    _enter(client)
    manager = village.extensions["villages"]
    workspace = next(iter(manager.workspaces.values()))
    probe = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sandbox_worker, tempfile; from pathlib import Path; assert Path(tempfile.gettempdir()) == Path.cwd(); f=tempfile.NamedTemporaryFile(prefix='sandbox-probe-',delete=False); f.write(b'synthetic artifact'); f.close(); print('workspace-tempfile=1')",
        ],
        cwd=workspace["directory"],
        env=environment,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert probe.returncode == 0
    assert "workspace-tempfile=1" in probe.stdout
    assert len(list(workspace["directory"].glob("sandbox-probe-*"))) == 1
    manager.destroy(workspace["id"])
    assert not workspace["directory"].exists()


def test_gateway_creates_a_private_parent_under_a_shared_umask(tmp_path):
    from sandbox_runtime import create_gateway

    binary = os.environ.get(
        "OPENLEG_SANDBOX_POSTGRES_BIN", "/usr/lib/postgresql/16/bin"
    )
    if not (Path(binary) / "initdb").is_file():
        pytest.skip("requires local PostgreSQL 16 binaries")
    previous = os.umask(0o002)
    try:
        gateway = create_gateway(tmp_path / ".scratch" / "sandbox", postgres_bin=binary)
    finally:
        os.umask(previous)
    try:
        assert gateway.test_client().get("/sandbox").status_code == 200
        assert (tmp_path / ".scratch").stat().st_mode & 0o077 == 0
    finally:
        gateway.extensions["villages"].close()


@pytest.mark.parametrize("failure", [RuntimeError, OSError, psycopg2.OperationalError])
def test_failed_worker_provisioning_returns_an_unavailable_page_not_capacity(
    village, monkeypatch, failure
):
    def fail(*args, **kwargs):
        raise failure("synthetic private startup diagnostic")

    manager = village.extensions["villages"]
    monkeypatch.setattr(manager, "_provision", fail)
    client = village.test_client()
    entry = client.get("/sandbox")
    response = client.post(
        "/sandbox/start", data={"csrf_token": _csrf(entry), "persona": "resident"}
    )
    assert response.status_code == 503
    assert "Das Demodorf kann gerade nicht gestartet werden." in response.text
    assert "Alle Demodörfer sind gerade belegt." not in response.text
    assert "private startup diagnostic" not in response.text
    assert len(manager.workspaces) == 0


def test_failed_provision_cleanup_is_retried_before_refusing_capacity(
    village, monkeypatch
):
    manager = village.extensions["villages"]
    manager.max_workspaces = 1
    first, second = village.test_client(), village.test_client()

    def fail_start(*args, **kwargs):
        raise RuntimeError("synthetic worker startup failure")

    def fail_cleanup(*args, **kwargs):
        raise psycopg2.OperationalError("synthetic cleanup failure")

    with monkeypatch.context() as scoped:
        scoped.setattr(manager, "_provision", fail_start)
        scoped.setattr(manager, "destroy", fail_cleanup)
        entry = first.get("/sandbox")
        assert (
            first.post(
                "/sandbox/start",
                data={"csrf_token": _csrf(entry), "persona": "resident"},
            ).status_code
            == 503
        )
    assert len(manager.workspaces) == 1
    entry = second.get("/sandbox")
    response = second.post(
        "/sandbox/start", data={"csrf_token": _csrf(entry), "persona": "resident"}
    )
    assert response.status_code == 302
    assert second.get(response.location, follow_redirects=True).status_code == 200
    assert len(manager.workspaces) == 1
    assert next(iter(manager.workspaces.values()))["ready"]


def test_one_cleanup_error_does_not_skip_another_expired_village(village, monkeypatch):
    first, second = village.test_client(), village.test_client()
    _enter(first)
    _enter(second)
    manager = village.extensions["villages"]
    first_id, second_id = list(manager.workspaces)
    for workspace in manager.workspaces.values():
        workspace["created"] -= manager.lifetime_seconds + 1
    original = manager.destroy

    def fail_first(identifier, **options):
        if identifier == first_id:
            raise OSError("synthetic cleanup failure")
        return original(identifier, **options)

    with monkeypatch.context() as scoped:
        scoped.setattr(manager, "destroy", fail_first)
        manager.reap()
    assert second_id not in manager.workspaces
    assert first_id in manager.workspaces
    manager.reap()
    assert not manager.workspaces


def test_expired_access_stays_denied_during_cleanup_failure_and_reused_pid(
    village, tmp_path
):
    client = village.test_client()
    _enter(client)
    manager = village.extensions["villages"]
    workspace = next(iter(manager.workspaces.values()))
    workspace["created"] -= manager.lifetime_seconds + 1
    manager.postgres.close()
    assert client.get(_path(client, "/dashboard")).status_code == 410
    process = workspace["process"]
    # Expired access can be denied while the background retirement still runs.
    # Finish that attempt before substituting a reused Popen identity below.
    process.wait(timeout=10)
    with workspace["operation"]:
        assert process.poll() is not None
        assert workspace["worker_stopped"] is True
    original_pid = process.pid
    unrelated = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        cwd=tmp_path,
        start_new_session=True,
    )
    try:
        process.pid = unrelated.pid
        assert client.get(_path(client, "/dashboard")).status_code == 410
        workspace["retry_at"] = 0
        assert manager.destroy(workspace["id"], retry=True) is False
        with pytest.raises(subprocess.TimeoutExpired):
            unrelated.wait(timeout=0.3)
    finally:
        process.pid = original_pid
        if unrelated.poll() is None:
            unrelated.terminate()
        unrelated.wait(timeout=5)


@pytest.mark.parametrize(
    "query, expected",
    [("?konto=founder", "founder"), ("?konto=../admin", "resident"), ("", "resident")],
)
def test_entry_preselects_only_a_known_fictional_account(village, query, expected):
    page = village.test_client().get("/sandbox" + query)
    assert page.status_code == 200
    assert re.findall(r'value="([a-z]+)" checked', page.text) == [expected]
    assert page.text.count('id="konto-' + expected + '"') == 1
