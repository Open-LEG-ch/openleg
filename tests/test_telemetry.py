# SPDX-License-Identifier: AGPL-3.0-or-later
"""Operational telemetry through authenticated HTTP and real PostgreSQL."""

import json
import logging
import os
import subprocess
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import contextmanager, nullcontext
from datetime import UTC, datetime, timedelta
from multiprocessing import get_context
from pathlib import Path
from time import monotonic, sleep
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

import psycopg2
import pytest
from limits.storage import MemoryStorage
from psycopg2.extras import RealDictCursor
from psycopg2.pool import ThreadedConnectionPool

import billing_readings
import database as db
import deepsign_integration
import telemetry
import telemetry_audit
from sandbox_runtime import LocalPostgres
from security_extensions import limiter
from store import telemetry as store
from tests import test_dashboard_access_routes, test_interest_postgres

app_module = test_dashboard_access_routes.app_module
interest_database = test_interest_postgres.interest_database
pytestmark = pytest.mark.integration
BASE = "/api/telemetry/v1/communities/community-a/installations"


@pytest.fixture
def telemetry_client(interest_database, app_module):
    for actor in ("owner", "viewer", "other"):
        assert db.save_building(
            actor,
            f"{actor}@example.ch",
            {"address": "Synthetic street", "lat": 47, "lon": 8, "bfs_number": 261},
            {"share_with_neighbors": True},
            verified=True,
        )
    with db.get_connection() as conn, conn.cursor() as cur:
        cur.execute(
            "INSERT INTO communities(community_id,name) VALUES ('community-a','A'),('community-b','B')"
        )
        cur.execute(
            "INSERT INTO community_members(community_id,building_id,status,role) VALUES ('community-a','owner','confirmed','member'),('community-a','viewer','confirmed','admin'),('community-b','other','confirmed','admin')"
        )
    client = app_module.web.test_client()
    test_dashboard_access_routes._set_session(client, "owner")
    return client


def enroll(client, **overrides):
    payload = {
        "name": "Roof",
        "device_id": "inverter-1",
        "source_id": "local-reader",
        "cadence_seconds": 30,
        **overrides,
    }
    response = client.post(BASE, json=payload, headers={"X-CSRF-Token": "csrf-secret"})
    assert response.status_code == 201, response.text
    return response.json["installation"]["id"], response.json["credential"]


def sample(**overrides):
    return {
        "sample_id": "sample-1",
        "sequence": 1,
        "device_id": "inverter-1",
        "source_id": "local-reader",
        "cadence_seconds": 30,
        "metric": "power",
        "unit": "W",
        "value": "123.5",
        "direction": "generation",
        "measurement_location": "pv_inverter",
        "quality": "measured",
        "observed_at": datetime.now(UTC).isoformat(),
        **overrides,
    }


def ingest(client, installation, token, samples):
    return client.post(
        f"{BASE}/{installation}/samples",
        json={"schema_version": "telemetry/1", "samples": samples},
        headers={"Authorization": "Bearer " + token},
    )


def test_owner_enrolment_and_private_ingestion(telemetry_client):
    client = telemetry_client
    installation, token = enroll(client)
    assert token.startswith("olt_")
    response = ingest(client, installation, token, [sample()])
    assert response.status_code == 201, response.text
    assert response.json == {
        "schema_version": "telemetry/1",
        "accepted": 1,
        "duplicates": 0,
    }
    response = client.get(f"{BASE}/{installation}/samples")
    assert response.status_code == 200
    row = response.json["samples"][0]
    assert row["value"] == "123.5"
    assert row["observed_at"] and row["received_at"]
    assert row["freshness"] == "fresh"
    assert response.headers["Cache-Control"] == "no-store"
    assert token not in response.text
    with db.get_connection() as conn, conn.cursor() as cur:
        for table in ("meter_readings", "metering_point_readings", "billing_periods"):
            cur.execute(f"SELECT COUNT(*) AS n FROM {table}")
            assert cur.fetchone()["n"] == 0
    now = datetime.now(UTC)
    with pytest.raises(billing_readings.PeriodDataError, match="no_readings"):
        billing_readings.load_period_frames(
            "community-a", now - timedelta(hours=1), now
        )
    assert (
        client.get(
            "/api/operator/v1/communities/community-a/billing/periods",
            headers={"Authorization": "Bearer " + token},
        ).status_code
        == 401
    )


def change(client, installation, action, payload=None):
    return client.post(
        f"{BASE}/{installation}/{action}",
        json=payload,
        headers={"X-CSRF-Token": "csrf-secret"},
    )


def _flush_audit():
    worker = telemetry_audit._worker
    if worker is not None:
        worker.queue.join()


def _disconnect_audit():
    _flush_audit()
    worker = telemetry_audit._worker
    if worker is not None:
        if worker.connection is not None:
            worker.connection.close()
            worker.connection = None
        worker._retry_at = 0
        worker._retry_delay = 1
        with worker._drop_lock:
            worker._drops = None
        worker._pending_drops = None


@pytest.fixture(autouse=True)
def audit_queue(interest_database, monkeypatch):
    _disconnect_audit()
    with db.get_connection() as conn:
        database_name = conn.info.dbname
    url = urlsplit(os.environ["DATABASE_URL"])
    monkeypatch.setattr(
        db, "DATABASE_URL", urlunsplit(url._replace(path=f"/{database_name}"))
    )
    yield
    _disconnect_audit()


def _audit_rows():
    _flush_audit()
    with db.get_connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT * FROM telemetry_audit_events ORDER BY id")
        return cur.fetchall()


def _audit_events(event_type="TELEMETRY_ACCESS"):
    return [
        row["budget_details"]
        or {
            "action": row["action"],
            "decision": row["decision"],
            "reason": row["reason"],
            "community_id": row["community_id"],
            "installation_id": row["installation_id"],
            "actor_type": row["actor_type"],
            "actor_id": row["actor_id"],
        }
        for row in _audit_rows()
        if row["event_type"] == event_type
    ]


def _clear_audit():
    _flush_audit()
    with db.get_connection() as conn, conn.cursor() as cur:
        cur.execute("DELETE FROM telemetry_audit_events")


def test_access_decisions_are_audited(telemetry_client):
    client = telemetry_client
    other_community = "551eeaec-0a24-4ece-b8a7-ac5a32456438"
    with db.get_connection() as conn, conn.cursor() as cur:
        cur.execute(
            "INSERT INTO communities(community_id,name) VALUES (%s,'Other LEG')",
            (other_community,),
        )
    installation, credential = enroll(client)
    reading = sample(value="987654321.123")
    assert ingest(client, installation, credential, [reading]).status_code == 201
    assert client.get(f"{BASE}/{installation}/samples").status_code == 200
    assert client.head(f"{BASE}/{installation}/samples").status_code == 200
    assert client.get("/dashboard/telemetry").status_code == 200
    wrong_scope = BASE.replace("community-a", other_community)
    assert client.get(f"{wrong_scope}/{installation}/samples").status_code == 403
    assert client.head(f"{wrong_scope}/{installation}/samples").status_code == 403
    assert change(client, installation, "revoke").status_code == 200
    assert ingest(client, installation, credential, [reading]).status_code == 401

    def event(action, decision, reason, *, community="community-a", ingestion=False):
        return {
            "actor_type": "installation" if ingestion else "building",
            "actor_id": installation if ingestion else "owner",
            "installation_id": installation,
            "community_id": community,
            "action": action,
            "decision": decision,
            "reason": reason,
        }

    rows = _audit_rows()
    assert len(rows) == 9
    assert all(
        datetime.now(UTC) - timedelta(seconds=10)
        < row["created_at"]
        <= datetime.now(UTC)
        and row["client_address"] == "127.0.0.1"
        for row in rows
    )
    assert _audit_events() == [
        event("enroll", "allow", "ok"),
        event("ingest", "allow", "ok", ingestion=True),
        event("read_samples", "allow", "ok"),
        event("read_samples", "allow", "ok"),
        {
            **event("read_owner_dashboard", "allow", "ok"),
            "community_id": None,
            "installation_id": None,
        },
        event("read_samples", "deny", "telemetry_forbidden", community="[unverified]"),
        event("read_samples", "deny", "telemetry_forbidden", community="[unverified]"),
        event("revoke", "allow", "ok"),
        event("ingest", "deny", "invalid_telemetry_credential", ingestion=True),
    ]
    for private in (credential, "csrf-secret", reading["value"], reading["device_id"]):
        assert private not in str(rows)


def test_rejected_retention_change_audits_verified_community(telemetry_client):
    installation, _ = enroll(telemetry_client)
    _clear_audit()
    response = change(
        telemetry_client,
        installation,
        "retention",
        {"raw_retention_days": 8, "aggregate_retention_days": 90},
    )
    assert response.status_code == 400
    assert response.json == {"error": "invalid_telemetry"}
    assert _audit_events() == [
        {
            "actor_type": "building",
            "actor_id": "owner",
            "installation_id": installation,
            "community_id": "community-a",
            "action": "retention",
            "decision": "deny",
            "reason": "invalid_telemetry",
        }
    ]


def test_audit_omits_untrusted_scope_and_action_text(telemetry_client):
    client = telemetry_client
    installation, credential = enroll(client)
    _clear_audit()
    wrong_scope = BASE.replace("community-a", credential)
    response = client.post(
        f"{wrong_scope}/{installation}/{credential}",
        headers={"X-CSRF-Token": "csrf-secret"},
    )
    assert response.status_code == 403
    assert _audit_events() == [
        {
            "actor_type": "building",
            "actor_id": "owner",
            "installation_id": installation,
            "community_id": "[unverified]",
            "action": "change",
            "decision": "deny",
            "reason": "telemetry_forbidden",
        }
    ]
    assert credential not in str(_audit_rows())


def test_https_redirect_does_not_audit_an_access_decision(app_module):
    web = app_module.create_app(
        {
            "TESTING": True,
            "APP_BASE_URL": "https://example.ch",
            "RATELIMIT_STORAGE_URI": "memory://",
        },
        load_environment=False,
        check_database=False,
    )
    unverified = "olt_" + "x" * 43
    response = web.test_client().get(
        BASE.replace("community-a", unverified), base_url="http://example.ch"
    )
    assert response.status_code == 302
    assert response.headers["Location"].startswith("https://example.ch/")
    assert _audit_events() == []


@pytest.mark.parametrize("method", ["DELETE", "POST"])
def test_both_delete_routes_are_audited(telemetry_client, method):
    installation, _ = enroll(telemetry_client)
    path = f"{BASE}/{installation}"
    if method == "POST":
        path += "/delete"
    _clear_audit()
    response = telemetry_client.open(
        path, method=method, headers={"X-CSRF-Token": "csrf-secret"}
    )
    assert response.status_code == 200
    (event,) = _audit_events()
    assert (event["action"], event["decision"]) == ("delete", "allow")
    assert (event["installation_id"], event["community_id"]) == (
        installation,
        "community-a",
    )


@pytest.fixture(autouse=True)
def audit_clock(monkeypatch):
    # One second before a UTC minute boundary.
    now = [(30_000_000 + (uuid4().int % 100_000_000)) * 60 + 59]
    monkeypatch.setattr(telemetry_audit, "time", lambda: now[0])
    return now


@pytest.mark.parametrize(
    ("backend", "summary_scope"),
    [("memory", "worker"), ("fallback", "worker"), ("redis", "global")],
)
def test_audit_budgets_are_independent_and_summarize_suppression(
    app_module,
    telemetry_client,
    audit_clock,
    monkeypatch,
    backend,
    summary_scope,
):
    storage_uri = "memory://"
    if backend in {"fallback", "redis"}:
        storage_uri = os.environ.get("TEST_TELEMETRY_REDIS_URL")
        if not storage_uri:
            pytest.skip("requires a private TEST_TELEMETRY_REDIS_URL")

    def create_worker_app():
        app = app_module.create_app(
            {
                "TESTING": True,
                "APP_BASE_URL": "http://localhost",
                "RATELIMIT_ENABLED": True,
                "RATELIMIT_STORAGE_URI": storage_uri,
            },
            load_environment=False,
            check_database=False,
        )
        test_dashboard_access_routes._disable_rate_limit_hooks(app)
        if backend == "fallback":
            monkeypatch.setattr(limiter.storage, "check", lambda: False)
            monkeypatch.setattr(limiter, "_storage_dead", True)
        return app

    app = create_worker_app()

    def denied(source):
        scope = BASE.replace("community-a", f"unverified-{source}")
        response = app.test_client().get(
            f"{scope}/{uuid4()}/samples",
            environ_overrides={"REMOTE_ADDR": f"192.0.2.{source}"},
        )
        assert response.status_code == 401

    def allowed(source):
        client = app.test_client()
        actor = "owner" if source % 2 else "viewer"
        test_dashboard_access_routes._set_session(client, actor)
        response = client.get(
            BASE, environ_overrides={"REMOTE_ADDR": f"198.51.100.{source}"}
        )
        assert response.status_code == 200

    def count_decisions():
        events = _audit_events()
        return (
            sum(event["decision"] == "allow" for event in events),
            sum(event["decision"] == "deny" for event in events),
        )

    window = audit_clock[0] // 60
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(allowed, range(1, 64)))
        list(pool.map(denied, range(1, 64)))
    if backend == "redis":
        # A fresh limiter instance must see the same Redis counters.
        app = create_worker_app()
    allowed(64)
    assert app.test_client().get("/dashboard/telemetry").status_code == 401
    assert count_decisions() == (60, 60)

    for event in (
        "TELEMETRY_ALLOW_BUDGET_EXHAUSTED",
        "TELEMETRY_ACCESS_BUDGET_EXHAUSTED",
    ):
        assert _audit_events(event) == [{"window": window, "cap": 60}]
    for event in ("TELEMETRY_ALLOWS_SUPPRESSED", "TELEMETRY_DENIALS_SUPPRESSED"):
        assert _audit_events(event) == []

    audit_clock[0] += 1
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(allowed, range(65, 67)))
        list(pool.map(denied, range(65, 67)))
    assert count_decisions() == (62, 62)
    for event in (
        "TELEMETRY_ALLOW_BUDGET_EXHAUSTED",
        "TELEMETRY_ACCESS_BUDGET_EXHAUSTED",
    ):
        assert _audit_events(event) == [{"window": window, "cap": 60}]
    for event in ("TELEMETRY_ALLOWS_SUPPRESSED", "TELEMETRY_DENIALS_SUPPRESSED"):
        assert _audit_events(event) == [
            {"scope": summary_scope, "window": window, "suppressed": 4}
        ]


@pytest.mark.parametrize("command", ["EVALSHA", "GET"])
def test_stalled_redis_audit_preserves_http_latency(
    app_module, monkeypatch, audit_clock, record_property, command
):
    storage_uri = os.environ.get("TEST_TELEMETRY_REDIS_URL")
    if not storage_uri:
        pytest.skip("requires a private TEST_TELEMETRY_REDIS_URL")
    web = app_module.create_app(
        {
            "TESTING": True,
            "APP_BASE_URL": "http://localhost",
            "RATELIMIT_ENABLED": True,
            "RATELIMIT_STORAGE_URI": storage_uri,
        },
        load_environment=False,
        check_database=False,
    )
    redis = limiter.limiter.storage.storage
    execute = redis.execute_command
    stalled = []

    def stall_audit_command(*args, **kwargs):
        if args[0] == command and any(
            isinstance(arg, str) and "openleg:telemetry:audit:denials:" in arg
            for arg in args[1:]
        ):
            stalled.append(args[0])
            sleep(1)
        return execute(*args, **kwargs)

    monkeypatch.setattr(redis, "execute_command", stall_audit_command)
    client = web.test_client()
    started = monotonic()
    response = client.get(BASE)
    elapsed = monotonic() - started
    record_property("response_seconds", elapsed)
    assert response.status_code == 401
    assert response.json == {"error": "session_required"}
    assert elapsed < 0.25, f"denial response took {elapsed:.3f}s"
    assert [event["reason"] for event in _audit_events()] == ["session_required"]
    assert stalled == [command]


def test_blocked_audit_does_not_delay_requests_and_drops_events(
    app_module, audit_clock, capfd, caplog, monkeypatch, record_property
):
    web = app_module.web
    monkeypatch.setenv("ADMIN_TOKEN", "audit-test-admin")
    monkeypatch.setattr(
        deepsign_integration, "verify_webhook_signature", lambda *_: True
    )
    monkeypatch.setattr(
        deepsign_integration, "handle_webhook", lambda _: {"action": "audit-test"}
    )
    caplog.set_level(logging.INFO, logger=app_module.logger.name)
    clock_offset = [0]
    monkeypatch.setattr(
        telemetry_audit, "monotonic", lambda: monotonic() + clock_offset[0]
    )

    def fill_queue():
        with web.test_request_context():
            response = web.response_class(status=200)
            for actor in range(259):
                telemetry_audit.log_decision(
                    response, action="read_samples", actor=f"actor-{actor}"
                )

    with ThreadPoolExecutor(max_workers=3) as pool:
        with db.get_connection() as conn, conn.cursor() as cur:
            cur.execute("LOCK telemetry_audit_events IN ACCESS EXCLUSIVE MODE")
            denial = pool.submit(web.test_client().get, BASE)
            assert denial.result(timeout=0.25).status_code == 401
            deadline = monotonic() + 1
            while monotonic() < deadline:
                cur.execute("SELECT pg_stat_clear_snapshot()")
                cur.execute("""
                    SELECT 1 FROM pg_stat_activity
                    WHERE application_name = 'openleg-telemetry-audit'
                        AND datname = current_database() AND wait_event_type = 'Lock'
                """)
                if cur.fetchone() is not None:
                    break
                sleep(0.005)
            else:
                pytest.fail("the audit INSERT never waited on the table lock")

            started = monotonic()
            filled = pool.submit(fill_queue)
            admin = pool.submit(web.test_client().get, "/admin/overview")
            normal = pool.submit(web.test_client().post, "/webhook/deepsign")
            done, _ = wait([filled, admin, normal], timeout=0.25)
            record_property("request_and_enqueue_seconds", monotonic() - started)
            assert done == {filled, admin, normal}
            filled.result()
            assert admin.result().status_code == 403
            assert normal.result().status_code == 200
            # The connection must time out while the table is still locked.
            pool.submit(_flush_audit).result(timeout=1.5)

    assert "ADMIN_ACCESS_DENIED" in caplog.text
    assert "[DEEPSIGN] Webhook: audit-test" in caplog.text
    assert _audit_rows() == []
    assert capfd.readouterr() == ("", "")
    clock_offset[0] += 61
    dropped_at = datetime.fromtimestamp(audit_clock[0], UTC).isoformat()
    audit_clock[0] += 61
    assert web.test_client().get(BASE).status_code == 401
    (event,) = _audit_events()
    assert event["reason"] == "session_required"
    (summary,) = [row for row in _audit_rows() if row["decision"] == "dropped"]
    assert summary["event_type"] == "TELEMETRY_AUDIT_DROPPED"
    # Three overflowed the queue, one timed out and 256 hit the backoff.
    assert summary["budget_details"] == {
        "count": 260,
        "first_dropped_at": dropped_at,
        "last_dropped_at": dropped_at,
    }
    assert capfd.readouterr() == ("", "")


def test_committed_audit_batch_is_retried_without_inflating_drops(
    app_module, audit_clock, monkeypatch
):
    client = app_module.web.test_client()
    worker = telemetry_audit._get_worker()
    worker._drop(3)
    wait_for_connection = telemetry_audit._wait_for_connection
    writes = []
    committed_rows = []
    clock_offset = [0]
    monkeypatch.setattr(
        telemetry_audit, "monotonic", lambda: monotonic() + clock_offset[0]
    )

    def lose_first_write_result(conn, timeout):
        wait_for_connection(conn, timeout)
        if timeout != 1:
            return
        writes.append(conn)
        if len(writes) == 1:
            with db.get_connection() as observer, observer.cursor() as cur:
                cur.execute("""
                    SELECT event_type, budget_details FROM telemetry_audit_events
                    ORDER BY id
                """)
                committed_rows.extend(cur.fetchall())
            raise TimeoutError

    monkeypatch.setattr(
        telemetry_audit, "_wait_for_connection", lose_first_write_result
    )

    assert (
        client.get(BASE, environ_overrides={"REMOTE_ADDR": "192.0.2.1"}).status_code
        == 401
    )
    _flush_audit()
    first_batch_attempts = len(writes)
    clock_offset[0] += 31
    assert (
        client.get(BASE, environ_overrides={"REMOTE_ADDR": "192.0.2.2"}).status_code
        == 401
    )

    rows = _audit_rows()
    dropped_at = datetime.fromtimestamp(audit_clock[0], UTC).isoformat()
    assert committed_rows == [
        {"event_type": "TELEMETRY_ACCESS", "budget_details": None},
        {
            "event_type": "TELEMETRY_AUDIT_DROPPED",
            "budget_details": {
                "count": 3,
                "first_dropped_at": dropped_at,
                "last_dropped_at": dropped_at,
            },
        },
    ]
    assert [
        row["client_address"] for row in rows if row["event_type"] == "TELEMETRY_ACCESS"
    ] == ["192.0.2.1", "192.0.2.2"]
    assert [
        row["budget_details"]["count"]
        for row in rows
        if row["event_type"] == "TELEMETRY_AUDIT_DROPPED"
    ] == [3]
    assert first_batch_attempts == 2
    assert writes[0] is not writes[1]


def test_drop_summary_is_retried_after_postgres_rejects_it(
    app_module, audit_clock, capfd, monkeypatch
):
    client = app_module.web.test_client()
    now = [0]
    monkeypatch.setattr(telemetry_audit, "monotonic", lambda: now[0])

    with db.get_connection() as conn, conn.cursor() as cur:
        cur.execute("""
            ALTER TABLE telemetry_audit_events ADD CONSTRAINT reject_access
            CHECK (event_type <> 'TELEMETRY_ACCESS')
        """)
    first_drop = datetime.fromtimestamp(audit_clock[0], UTC).isoformat()
    assert client.get(BASE).status_code == 401
    assert _audit_rows() == []

    with db.get_connection() as conn, conn.cursor() as cur:
        cur.execute("""
            ALTER TABLE telemetry_audit_events
            DROP CONSTRAINT reject_access, ADD CONSTRAINT reject_summary
            CHECK (event_type <> 'TELEMETRY_AUDIT_DROPPED')
        """)
    now[0] += 1
    audit_clock[0] += 60
    last_drop = datetime.fromtimestamp(audit_clock[0], UTC).isoformat()
    assert client.get(BASE).status_code == 401
    assert _audit_rows() == []

    with db.get_connection() as conn, conn.cursor() as cur:
        cur.execute("ALTER TABLE telemetry_audit_events DROP CONSTRAINT reject_summary")
    now[0] += 2
    audit_clock[0] += 60
    assert client.get(BASE).status_code == 401
    assert len(_audit_events()) == 1
    assert _audit_events("TELEMETRY_AUDIT_DROPPED") == [
        {"count": 2, "first_dropped_at": first_drop, "last_dropped_at": last_drop}
    ]

    assert client.get(BASE).status_code == 401
    assert len(_audit_events()) == 2
    assert len(_audit_events("TELEMETRY_AUDIT_DROPPED")) == 1
    assert capfd.readouterr() == ("", "")


def test_stale_audit_decision_cannot_reopen_expired_budget(audit_clock):
    worker = telemetry_audit._AuditWorker()
    storage = MemoryStorage()
    window = audit_clock[0] // 60
    key = f"openleg:telemetry:audit:allows:{window}"
    storage.incr(key, expiry=120, amount=60)
    audit_clock[0] += 121
    storage.clear(key)  # Model the counter expiring while the decision is queued.
    details = {"decision": "allow", "time": datetime.now(UTC).isoformat()}

    assert list(worker._budgeted_rows(details, "192.0.2.45", storage, window)) == []
    assert storage.get(key) == 0
    assert _audit_events() == []


@pytest.mark.parametrize("operation", ["incr", "get"])
def test_audit_storage_failure_preserves_the_http_denial(
    app_module, monkeypatch, audit_clock, operation
):
    def unavailable(*args, **kwargs):
        raise OSError("storage unavailable")

    storage = limiter.limiter.storage
    if operation == "incr":
        monkeypatch.setattr(storage, "incr", unavailable)
    else:
        # MemoryStorage.incr reads the current key before it increments.
        get = storage.get
        previous_window = audit_clock[0] // 60 - 1

        def fail_summary_read(key):
            if key.endswith(f":{previous_window}"):
                unavailable()
            return get(key)

        monkeypatch.setattr(storage, "get", fail_summary_read)
    response = app_module.web.test_client().get(BASE)
    assert response.status_code == 401
    assert response.json == {"error": "session_required"}
    # A failed summary read still leaves this window's counter usable.
    assert [event["reason"] for event in _audit_events()] == (
        ["session_required"] if operation == "get" else []
    )
    assert _audit_events("TELEMETRY_DENIALS_SUPPRESSED") == []
    assert _audit_events("TELEMETRY_ACCESS_BUDGET_EXHAUSTED") == []


def test_auditing_anonymous_denial_does_not_write_through_request_pool(
    telemetry_client, monkeypatch
):
    statements = []
    connect = db.get_connection

    class CursorSpy(RealDictCursor):
        def execute(self, query, vars=None):
            super().execute(query, vars)
            statements.append((query, self.statusmessage))

    @contextmanager
    def connection_spy():
        with connect() as conn:
            factory = conn.cursor_factory
            conn.cursor_factory = CursorSpy
            try:
                yield conn
            finally:
                conn.cursor_factory = factory

    monkeypatch.setattr(db, "get_connection", connection_spy)
    response = telemetry_client.application.test_client().get(BASE)
    assert response.status_code == 401
    assert [event["reason"] for event in _audit_events()] == ["session_required"]
    assert all(
        status.startswith("SELECT") and "FOR UPDATE" not in query.upper()
        for query, status in statements
    )


def test_http_limiter_rejection_does_not_emit_an_audit_event(
    telemetry_client, app_module, audit_clock
):
    web = app_module.create_app(
        {
            "TESTING": True,
            "APP_BASE_URL": "http://localhost",
            "RATELIMIT_ENABLED": True,
            "RATELIMIT_STORAGE_URI": "memory://",
        },
        load_environment=False,
        check_database=False,
    )
    client = web.test_client()
    installation, _ = enroll(telemetry_client)
    path = f"{BASE}/{installation}/samples"
    for _ in range(120):
        assert client.post(path).status_code == 401
    audit_clock[0] += 1
    _clear_audit()
    assert client.post(path).status_code == 429
    assert _audit_events() == []
    assert _audit_events("TELEMETRY_ACCESS_BUDGET_EXHAUSTED") == []
    assert _audit_events("TELEMETRY_DENIALS_SUPPRESSED") == []


def test_ingestion_allow_audit_is_bounded_per_installation(telemetry_client):
    client = telemetry_client
    installation, credential = enroll(client)
    _clear_audit()
    reading = sample()
    for _ in range(3):
        assert ingest(client, installation, credential, [reading]).status_code == 201
    # If the requests straddled a database minute boundary, both first requests
    # are sampled. The stored count is the number of requests in the last minute.
    with db.get_connection() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT rate_count FROM telemetry_installations WHERE id=%s",
            (installation,),
        )
        expected_events = 1 if cur.fetchone()["rate_count"] == 3 else 2
    events = _audit_events()
    assert len(events) == expected_events
    assert {(event["action"], event["decision"]) for event in events} == {
        ("ingest", "allow")
    }


def test_first_successful_ingestion_is_audited_after_invalid_upload(
    telemetry_client, audit_clock
):
    client = telemetry_client
    installation, credential = enroll(client)
    # Keep the database window fixed across requests, even at a minute boundary.
    with db.get_connection() as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE telemetry_installations SET rate_window=NOW() + INTERVAL '5 minutes' WHERE id=%s",
            (installation,),
        )
    _clear_audit()

    assert (
        ingest(client, installation, credential, [sample(value="invalid")]).status_code
        == 400
    )
    reading = sample()
    for _ in range(2):
        assert ingest(client, installation, credential, [reading]).status_code == 201
    assert [(event["action"], event["decision"]) for event in _audit_events()] == [
        ("ingest", "deny"),
        ("ingest", "allow"),
    ]
    with db.get_connection() as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE telemetry_installations SET rate_window=NOW() - INTERVAL '1 minute' WHERE id=%s",
            (installation,),
        )
    _clear_audit()
    assert ingest(client, installation, credential, [reading]).status_code == 201
    (event,) = _audit_events()
    assert (event["action"], event["decision"]) == ("ingest", "allow")


def test_enrollment_cap_audits_verified_community(telemetry_client, audit_clock):
    client = telemetry_client
    for _ in range(20):
        enroll(client)
    _clear_audit()

    response = client.post(
        BASE,
        json={
            "name": "Roof",
            "device_id": "inverter-1",
            "source_id": "local-reader",
            "cadence_seconds": 30,
        },
        headers={"X-CSRF-Token": "csrf-secret"},
    )
    assert response.status_code == 409
    (event,) = _audit_events()
    assert (event["action"], event["reason"], event["community_id"]) == (
        "enroll",
        "installation_limit",
        "community-a",
    )


def test_ingestion_rate_window_uses_time_after_lock(telemetry_client, monkeypatch):
    installation, token = enroll(telemetry_client)
    untouched, untouched_token = enroll(telemetry_client)
    with db.get_connection() as older, older.cursor() as cur:
        # Start the older transaction without taking the installation lock.
        cur.execute("""
            SELECT pg_sleep_until(
                date_trunc('minute', CURRENT_TIMESTAMP) + INTERVAL '1 minute'
            )
        """)
        assert store.charge_ingestion("community-a", installation, token) == 1

        # The newer connection has committed and released the lock.
        with monkeypatch.context() as patch:
            patch.setattr(db, "get_connection", lambda: nullcontext(older))
            assert store.charge_ingestion("community-a", installation, token) == 2
            assert (
                store.charge_ingestion("community-a", untouched, untouched_token) == 1
            )
    assert store.charge_ingestion("community-a", installation, token) == 3
    # Its first charge came from the old transaction, but belongs to this minute.
    assert store.charge_ingestion("community-a", untouched, untouched_token) == 2


def test_ingestion_rate_window_never_moves_backwards(telemetry_client):
    installation, token = enroll(telemetry_client)
    with db.get_connection() as conn, conn.cursor() as cur:
        cur.execute(
            """
            UPDATE telemetry_installations
            SET rate_window=date_trunc('minute', clock_timestamp()) + INTERVAL '5 minutes',
                rate_count=1
            WHERE id=%s RETURNING rate_window
            """,
            (installation,),
        )
        future_window = cur.fetchone()["rate_window"]
    assert store.charge_ingestion("community-a", installation, token) == 2
    with db.get_connection() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT rate_window FROM telemetry_installations WHERE id=%s",
            (installation,),
        )
        assert cur.fetchone()["rate_window"] == future_window


def test_credentials_are_bound_and_write_only(telemetry_client):
    client = telemetry_client
    first, token = enroll(client)
    second, second_token = enroll(client)
    assert ingest(client, second, token, [sample()]).status_code == 401
    wrong = client.post(
        f"{BASE.replace('community-a', 'community-b')}/{first}/samples",
        json={"schema_version": "telemetry/1", "samples": [sample()]},
        headers={"Authorization": "Bearer " + token},
    )
    assert wrong.status_code == 404
    with client.session_transaction() as session:
        session.clear()
    for suffix in ("samples", "aggregates", "export"):
        assert (
            client.get(
                f"{BASE}/{first}/{suffix}", headers={"Authorization": "Bearer " + token}
            ).status_code
            == 401
        )
    assert ingest(client, first, token, [sample()]).status_code == 201
    assert ingest(client, second, second_token, [sample()]).status_code == 201


def test_neighbor_consent_and_admin_role_do_not_grant_access(telemetry_client):
    client = telemetry_client
    installation, token = enroll(client)
    assert ingest(client, installation, token, [sample()]).status_code == 201
    test_dashboard_access_routes._set_session(client, "viewer")
    for suffix in ("samples", "aggregates", "export"):
        assert client.get(f"{BASE}/{installation}/{suffix}").status_code == 403
    assert change(client, installation, "rotate").status_code == 403
    test_dashboard_access_routes._set_session(client, "owner")
    assert (
        change(
            client, installation, "share", {"viewer_building_id": "other"}
        ).status_code
        == 403
    )
    assert (
        change(
            client, installation, "share", {"viewer_building_id": "viewer"}
        ).status_code
        == 200
    )
    test_dashboard_access_routes._set_session(client, "viewer")
    for suffix in ("samples", "aggregates", "export"):
        assert client.get(f"{BASE}/{installation}/{suffix}").status_code == 200
    assert (
        change(
            client,
            installation,
            "retention",
            {"raw_retention_days": 1, "aggregate_retention_days": 1},
        ).status_code
        == 403
    )
    test_dashboard_access_routes._set_session(client, "owner")
    assert (
        change(
            client, installation, "unshare", {"viewer_building_id": "viewer"}
        ).status_code
        == 200
    )
    test_dashboard_access_routes._set_session(client, "viewer")
    for suffix in ("samples", "aggregates", "export"):
        assert client.get(f"{BASE}/{installation}/{suffix}").status_code == 403
    test_dashboard_access_routes._set_session(client, "other")
    assert client.get(f"{BASE}/{installation}/samples").status_code == 403


def test_membership_and_verification_are_checked_on_every_use(telemetry_client):
    client = telemetry_client
    installation, token = enroll(client)
    with db.get_connection() as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE community_members SET status='invited' WHERE building_id='owner'"
        )
    assert ingest(client, installation, token, [sample()]).status_code == 403
    assert client.get(f"{BASE}/{installation}/samples").status_code == 403
    with db.get_connection() as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE community_members SET status='confirmed' WHERE building_id='owner'"
        )
        cur.execute("UPDATE buildings SET verified=FALSE WHERE building_id='owner'")
    assert ingest(client, installation, token, [sample()]).status_code == 403


@pytest.mark.parametrize(
    "override",
    [
        {"value": "NaN"},
        {"value": "Infinity"},
        {"value": True},
        {"value": -1},
        {"value": "1e99"},
        {"value": "0.00000000001"},
        {"unit": "kW"},
        {"metric": "command"},
        {"direction": "export"},
        {"direction": []},
        {"measurement_location": "unknown"},
        {"quality": "validated"},
        {"observed_at": "2026-01-01T00:00:00"},
        {
            "observed_at": lambda: (
                datetime.now(UTC) + timedelta(minutes=10)
            ).isoformat()
        },
        {"observed_at": lambda: (datetime.now(UTC) - timedelta(days=8)).isoformat()},
        {"sequence": True},
        {"url": "http://device.local/command"},
        {"interval_start": "2026-01-01T00:00:00Z"},
    ],
)
def test_invalid_samples_are_rejected_atomically(telemetry_client, override):
    override = {
        key: value() if callable(value) else value for key, value in override.items()
    }
    client = telemetry_client
    installation, token = enroll(client)
    response = ingest(
        client,
        installation,
        token,
        [
            sample(),
            sample(
                sample_id="second",
                sequence=2,
                **{k: v for k, v in override.items() if k != "sequence"},
            )
            if "sequence" not in override
            else sample(**override),
        ],
    )
    assert response.status_code == 400, response.text
    assert client.get(f"{BASE}/{installation}/samples").json["samples"] == []
    assert client.get(f"{BASE}/{installation}/aggregates").json["aggregates"] == []


@pytest.mark.parametrize(
    "override",
    [{"device_id": "other"}, {"source_id": "other"}, {"cadence_seconds": 60}],
)
def test_source_binding(telemetry_client, override):
    installation, token = enroll(telemetry_client)
    assert (
        ingest(telemetry_client, installation, token, [sample(**override)]).status_code
        == 403
    )


def test_missing_stale_and_skewed_timestamps_never_use_receipt_for_freshness(
    telemetry_client,
):
    client = telemetry_client
    installation, token = enroll(client)
    now = datetime.now(UTC)
    values = [
        sample(observed_at=None),
        sample(
            sample_id="old",
            sequence=2,
            observed_at=(now - timedelta(hours=2)).isoformat(),
        ),
        sample(
            sample_id="future",
            sequence=3,
            observed_at=(now + timedelta(minutes=2)).isoformat(),
        ),
    ]
    assert ingest(client, installation, token, values).status_code == 201
    rows = client.get(f"{BASE}/{installation}/samples").json["samples"]
    assert [r["freshness"] for r in rows] == ["unknown", "stale", "clock_skew"]
    assert rows[0]["observed_at"] is None
    assert (
        sum(
            r["sample_count"]
            for r in client.get(f"{BASE}/{installation}/aggregates").json["aggregates"]
        )
        == 2
    )


def test_counter_interval_and_power_stay_distinct(telemetry_client):
    client = telemetry_client
    installation, token = enroll(client)
    now = datetime.now(UTC)
    values = [
        sample(),
        sample(
            sample_id="counter",
            sequence=2,
            metric="energy_counter",
            unit="Wh",
            value=98765,
        ),
        sample(
            sample_id="interval",
            sequence=3,
            metric="interval_energy",
            unit="Wh",
            value=42,
            observed_at=now.isoformat(),
            interval_start=(now - timedelta(minutes=15)).isoformat(),
            interval_end=now.isoformat(),
        ),
    ]
    assert ingest(client, installation, token, values).status_code == 201
    rows = client.get(f"{BASE}/{installation}/samples").json["samples"]
    assert [(r["metric"], r["unit"]) for r in rows] == [
        ("power", "W"),
        ("energy_counter", "Wh"),
        ("interval_energy", "Wh"),
    ]
    assert len(client.get(f"{BASE}/{installation}/aggregates").json["aggregates"]) == 3


def test_replay_keeps_receipt_and_aggregate_and_survives_cleanup(telemetry_client):
    client = telemetry_client
    installation, token = enroll(client)
    original = sample(observed_at=None)
    assert ingest(client, installation, token, [original]).json["accepted"] == 1
    receipt = client.get(f"{BASE}/{installation}/samples").json["samples"][0][
        "received_at"
    ]
    retry = ingest(client, installation, token, [original])
    assert retry.json == {
        "schema_version": "telemetry/1",
        "accepted": 0,
        "duplicates": 1,
    }
    assert (
        client.get(f"{BASE}/{installation}/samples").json["samples"][0]["received_at"]
        == receipt
    )
    assert (
        ingest(
            client,
            installation,
            token,
            [{**original, "observed_at": datetime.now(UTC).isoformat()}],
        ).status_code
        == 409
    )
    with db.get_connection() as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE telemetry_samples SET received_at=CURRENT_TIMESTAMP-INTERVAL '8 days'"
        )
    assert client.get(f"{BASE}/{installation}/samples").json["samples"] == []
    assert store.cleanup()["samples_deleted"] == 1
    assert ingest(client, installation, token, [original]).status_code == 409
    assert (
        ingest(
            client, installation, token, [sample(sample_id="renamed", sequence=1)]
        ).status_code
        == 409
    )
    token = change(client, installation, "rotate").json["credential"]
    assert ingest(client, installation, token, [original]).status_code == 409
    assert client.get(f"{BASE}/{installation}/samples").json["samples"] == []


def test_duplicate_known_samples_do_not_inflate_aggregates(telemetry_client):
    client = telemetry_client
    installation, token = enroll(client)
    original = sample()
    assert ingest(client, installation, token, [original]).status_code == 201
    assert ingest(client, installation, token, [original]).json["duplicates"] == 1
    assert (
        client.get(f"{BASE}/{installation}/aggregates").json["aggregates"][0][
            "sample_count"
        ]
        == 1
    )


def test_revocation_rotation_and_deletion(telemetry_client):
    client = telemetry_client
    installation, token = enroll(client)
    assert ingest(client, installation, token, [sample()]).status_code == 201
    assert change(client, installation, "revoke").status_code == 200
    assert ingest(client, installation, token, [sample(sequence=2)]).status_code == 401
    assert client.get(f"{BASE}/{installation}/samples").status_code == 200
    rotated = change(client, installation, "rotate").json
    assert rotated["highwater"] == 1
    assert ingest(client, installation, token, [sample()]).status_code == 401
    assert (
        ingest(
            client,
            installation,
            rotated["credential"],
            [sample(sequence=2, sample_id="next")],
        ).status_code
        == 201
    )
    assert (
        change(
            client, installation, "share", {"viewer_building_id": "viewer"}
        ).status_code
        == 200
    )
    response = client.delete(
        f"{BASE}/{installation}", headers={"X-CSRF-Token": "csrf-secret"}
    )
    assert response.status_code == 200
    assert (
        ingest(client, installation, rotated["credential"], [sample()]).status_code
        == 404
    )
    assert client.get(f"{BASE}/{installation}/export").status_code == 404
    with db.get_connection() as conn, conn.cursor() as cur:
        for table in (
            "telemetry_installations",
            "telemetry_samples",
            "telemetry_aggregates",
            "telemetry_shares",
        ):
            cur.execute(f"SELECT COUNT(*) AS n FROM {table}")
            assert cur.fetchone()["n"] == 0


def test_shorter_retention_hides_and_deletes_old_data(telemetry_client):
    client = telemetry_client
    installation, token = enroll(client)
    assert (
        ingest(
            client,
            installation,
            token,
            [sample(observed_at=(datetime.now(UTC) - timedelta(days=2)).isoformat())],
        ).status_code
        == 201
    )
    assert (
        change(
            client,
            installation,
            "retention",
            {"raw_retention_days": 1, "aggregate_retention_days": 1},
        ).status_code
        == 200
    )
    assert client.get(f"{BASE}/{installation}/samples").json["samples"] == []
    assert client.get(f"{BASE}/{installation}/aggregates").json["aggregates"] == []
    with db.get_connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT COUNT(*) AS n FROM telemetry_samples")
        assert cur.fetchone()["n"] == 0
        cur.execute("SELECT COUNT(*) AS n FROM telemetry_aggregates")
        assert cur.fetchone()["n"] == 0
    assert (
        change(
            client,
            installation,
            "retention",
            {"raw_retention_days": 8, "aggregate_retention_days": 90},
        ).status_code
        == 400
    )


def test_rate_limit_counts_invalid_payloads_and_payload_size_is_bounded(
    telemetry_client, monkeypatch
):
    client = telemetry_client
    installation, token = enroll(client)
    headers = {"Authorization": "Bearer " + token, "Content-Type": "application/json"}
    monkeypatch.setattr(telemetry, "RATE_PER_MINUTE", 2)
    response = client.post(
        f"{BASE}/{installation}/samples",
        data="x" * (telemetry.MAX_BYTES + 1),
        headers=headers,
    )
    assert response.status_code == 413
    assert (
        client.post(
            f"{BASE}/{installation}/samples", data="{bad", headers=headers
        ).status_code
        == 400
    )
    response = ingest(client, installation, token, [sample()])
    assert response.status_code == 429
    assert response.headers["Retry-After"] == "60"
    assert response.headers["Cache-Control"] == "no-store"


def test_management_requires_csrf_and_credentials_are_hashed(telemetry_client, caplog):
    client = telemetry_client
    installation, token = enroll(client)
    assert client.post(f"{BASE}/{installation}/rotate").status_code == 403
    assert client.delete(f"{BASE}/{installation}").status_code == 403
    assert (
        ingest(client, installation, token, [sample(value="987654321.123")]).status_code
        == 201
    )
    assert (
        ingest(
            client,
            installation,
            token,
            [sample(value="987654321.123", device_id="private-source")],
        ).status_code
        == 403
    )
    with db.get_connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT * FROM telemetry_installations")
        assert token not in json.dumps(dict(cur.fetchone()), default=str)
    assert token not in caplog.text
    assert "987654321.123" not in caplog.text
    assert "private-source" not in caplog.text


def test_revocation_between_rate_check_and_write_is_respected(
    telemetry_client, monkeypatch
):
    client = telemetry_client
    installation, token = enroll(client)
    charge = store.charge_ingestion

    def revoke_after_charge(community, installation, credential):
        charge(community, installation, credential)
        store.change(community, installation, "owner", "revoke")

    monkeypatch.setattr(store, "charge_ingestion", revoke_after_charge)
    assert ingest(client, installation, token, [sample()]).status_code == 401
    assert client.get(f"{BASE}/{installation}/samples").json["samples"] == []


def test_aggregate_expiry_is_enforced_before_cleanup(telemetry_client):
    client = telemetry_client
    installation, token = enroll(client)
    assert ingest(client, installation, token, [sample()]).status_code == 201
    with db.get_connection() as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE telemetry_aggregates SET hour=CURRENT_TIMESTAMP-INTERVAL '91 days'"
        )
    assert client.get(f"{BASE}/{installation}/aggregates").json["aggregates"] == []
    assert store.cleanup()["aggregates_deleted"] == 1


def test_profile_deletion_cascades_operational_data(telemetry_client):
    client = telemetry_client
    installation, token = enroll(client)
    assert ingest(client, installation, token, [sample()]).status_code == 201
    assert (
        change(
            client, installation, "share", {"viewer_building_id": "viewer"}
        ).status_code
        == 200
    )
    with db.get_connection() as conn, conn.cursor() as cur:
        cur.execute("DELETE FROM buildings WHERE building_id='owner'")
        for table in (
            "telemetry_installations",
            "telemetry_samples",
            "telemetry_aggregates",
            "telemetry_shares",
        ):
            cur.execute(f"SELECT COUNT(*) AS n FROM {table}")
            assert cur.fetchone()["n"] == 0


@pytest.mark.parametrize("remove", ["delete", "status"])
def test_rejoining_needs_a_new_owner_share(telemetry_client, remove):
    client = telemetry_client
    installation, _ = enroll(client)
    assert (
        change(
            client, installation, "share", {"viewer_building_id": "viewer"}
        ).status_code
        == 200
    )
    with db.get_connection() as conn, conn.cursor() as cur:
        if remove == "delete":
            cur.execute("DELETE FROM community_members WHERE building_id='viewer'")
            cur.execute(
                "INSERT INTO community_members (community_id,building_id,status) VALUES ('community-a','viewer','confirmed')"
            )
        else:
            cur.execute(
                "UPDATE community_members SET status='invited' WHERE building_id='viewer'"
            )
            cur.execute(
                "UPDATE community_members SET status='confirmed' WHERE building_id='viewer'"
            )
        cur.execute("SELECT COUNT(*) AS n FROM telemetry_shares")
        assert cur.fetchone()["n"] == 0
    test_dashboard_access_routes._set_session(client, "viewer")
    for suffix in ("samples", "aggregates", "export"):
        assert client.get(f"{BASE}/{installation}/{suffix}").status_code == 403
    test_dashboard_access_routes._set_session(client, "owner")
    assert (
        change(
            client, installation, "share", {"viewer_building_id": "viewer"}
        ).status_code
        == 200
    )
    test_dashboard_access_routes._set_session(client, "viewer")
    assert client.get(f"{BASE}/{installation}/samples").status_code == 200


def test_shared_overview_timeout_keeps_verified_community(telemetry_client):
    installation, _ = enroll(telemetry_client)
    with db.get_connection() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT id FROM telemetry_installations WHERE id=%s FOR UPDATE",
            (installation,),
        )
        dashboard = telemetry_client.get("/leg/community/community-a/telemetry")
        api = telemetry_client.get(f"{BASE}/summary")
    assert dashboard.status_code == api.status_code == 503
    denials = [event for event in _audit_events() if event["decision"] == "deny"]
    assert [
        (event["action"], event["reason"], event["community_id"]) for event in denials
    ] == [
        ("read_community_dashboard", "telemetry_unavailable", "community-a"),
        ("read_summary", "telemetry_unavailable", "community-a"),
    ]


def test_audit_reconnects_after_postgres_restart(app_module, tmp_path, monkeypatch):
    postgres_bin = Path(
        os.getenv("OPENLEG_SANDBOX_POSTGRES_BIN", "/usr/lib/postgresql/16/bin")
    )
    if not (postgres_bin / "initdb").is_file():
        pytest.skip("requires local PostgreSQL 16 binaries")
    cluster = LocalPostgres(tmp_path / "pg", tmp_path / "socket", postgres_bin)
    try:
        pool = ThreadedConnectionPool(1, 1, cluster.dsn, cursor_factory=RealDictCursor)
        try:
            with monkeypatch.context() as setup:
                setup.setattr(db, "_connection_pool", pool)
                db.create_tables()
                db.create_tables()
                with db.get_connection() as conn, conn.cursor() as cur:
                    cur.execute(
                        "CREATE ROLE audit_writer LOGIN PASSWORD %s",
                        (cluster.password,),
                    )
                    cur.execute("GRANT CONNECT ON DATABASE postgres TO audit_writer")
                    cur.execute(
                        "GRANT INSERT ON telemetry_audit_events TO audit_writer"
                    )
        finally:
            pool.closeall()
        monkeypatch.setattr(
            db,
            "DATABASE_URL",
            psycopg2.extensions.make_dsn(cluster.dsn, user="audit_writer"),
        )

        client = app_module.web.test_client()

        def deny(address):
            assert (
                client.get(BASE, environ_overrides={"REMOTE_ADDR": address}).status_code
                == 401
            )
            _flush_audit()

        deny("192.0.2.1")
        worker = telemetry_audit._worker
        before = worker.connection
        assert before is not None
        subprocess.run(
            [
                str(postgres_bin / "pg_ctl"),
                "restart",
                "-D",
                str(cluster.data),
                "-l",
                str(cluster.directory / "postgres.log"),
                "-m",
                "fast",
                "-w",
            ],
            check=True,
            capture_output=True,
            timeout=15,
        )
        deny("192.0.2.2")
        assert before.closed
        assert worker.connection is not None
        assert worker.connection is not before
        reconnected = worker.connection
        deny("192.0.2.3")
        assert worker.connection is reconnected
        with psycopg2.connect(cluster.dsn) as conn, conn.cursor() as cur:
            cur.execute("""
                SELECT decision, client_address, budget_details
                FROM telemetry_audit_events ORDER BY id
            """)
            assert cur.fetchall() == [
                ("deny", "192.0.2.1", None),
                ("deny", "192.0.2.2", None),
                ("deny", "192.0.2.3", None),
            ]
    finally:
        _disconnect_audit()
        cluster.close()


def test_fork_recreates_audit_worker_and_connection(app_module, audit_clock):
    client = app_module.web.test_client()
    assert client.get(BASE).status_code == 401
    _flush_audit()
    parent = telemetry_audit._worker
    parent_pid = parent.connection.get_backend_pid()

    def audit_in_child():
        assert telemetry_audit._worker is None
        worker = telemetry_audit._get_worker()
        assert worker.connection is None
        worker.submit(
            {
                "decision": "deny",
                "reason": "session_required",
                "time": datetime.now(UTC),
                "action": "read_samples",
                "community_id": "[unverified]",
                "installation_id": None,
                "actor_type": "building",
                "actor_id": None,
            },
            "192.0.2.45",
            MemoryStorage(),
            audit_clock[0] // 60,
        )
        worker.queue.join()
        assert worker.connection.get_backend_pid() != parent_pid

    child = get_context("fork").Process(target=audit_in_child)
    child.start()
    try:
        child.join(timeout=5)
        assert child.exitcode == 0
    finally:
        if child.is_alive():
            child.kill()
            child.join()
        child.close()
    assert client.get(BASE).status_code == 401
    assert [row["client_address"] for row in _audit_rows()] == [
        "127.0.0.1",
        "192.0.2.45",
        "127.0.0.1",
    ]
    assert parent.connection.get_backend_pid() == parent_pid


def test_cron_prunes_only_expired_audit_events(app_module):
    with db.get_connection() as conn, conn.cursor() as cur:
        cur.execute("""
            INSERT INTO telemetry_audit_events (created_at, event_type, decision, client_address)
            SELECT CURRENT_TIMESTAMP - INTERVAL '91 days', 'TELEMETRY_ACCESS', 'deny', '192.0.2.1'
            FROM generate_series(1, 5001)
        """)
        cur.execute("""
            INSERT INTO telemetry_audit_events (created_at, event_type, decision, client_address)
            VALUES (CURRENT_TIMESTAMP - INTERVAL '89 days', 'TELEMETRY_ACCESS', 'deny', '192.0.2.2')
        """)
    response = app_module.web.test_client().post(
        "/api/cron/cleanup-telemetry",
        headers={"X-Cron-Secret": app_module.web.config["CRON_SECRET"]},
    )
    assert response.status_code == 200
    assert response.json["audit_events_deleted"] == 5001
    assert [row["client_address"] for row in _audit_rows()] == ["192.0.2.2"]
