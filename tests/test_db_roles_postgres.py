# SPDX-License-Identifier: AGPL-3.0-or-later
"""Exercise database ownership and runtime grants against PostgreSQL."""

import io
import os
import secrets
import subprocess
import sys
from contextlib import closing
from urllib.parse import urlsplit, urlunsplit

import psycopg2
import pytest
from psycopg2 import errors, sql

import database as db

pytestmark = pytest.mark.integration


@pytest.fixture
def split_database(monkeypatch):
    url = os.environ.get("DATABASE_URL")
    if not url:
        pytest.skip("requires PostgreSQL DATABASE_URL")
    parsed = urlsplit(url)
    name = f"openleg_roles_{secrets.token_hex(6)}"
    owner, runtime = f"{name}_owner", f"{name}_app"
    password = secrets.token_hex(16)
    admin_url = urlunsplit(parsed._replace(path=f"/{name}"))

    def role_url(role):
        host = parsed.netloc.rsplit("@", 1)[-1]
        return urlunsplit(
            parsed._replace(netloc=f"{role}:{password}@{host}", path=f"/{name}")
        )

    with closing(
        psycopg2.connect(urlunsplit(parsed._replace(path="/postgres")))
    ) as admin:
        admin.autocommit = True
        with admin.cursor() as cur:
            for role in (owner, runtime):
                cur.execute(
                    sql.SQL("CREATE ROLE {} LOGIN PASSWORD %s").format(
                        sql.Identifier(role)
                    ),
                    (password,),
                )
            cur.execute(
                sql.SQL("CREATE DATABASE {} OWNER {}").format(
                    sql.Identifier(name), sql.Identifier(owner)
                )
            )
        try:
            with (
                closing(psycopg2.connect(admin_url)) as conn,
                conn,
                conn.cursor() as cur,
            ):
                cur.execute(
                    sql.SQL("REVOKE TEMP ON DATABASE {} FROM PUBLIC").format(
                        sql.Identifier(name)
                    )
                )
                cur.execute("REVOKE CREATE ON SCHEMA public FROM PUBLIC")
            for key in tuple(os.environ):
                monkeypatch.delenv(key)
            for key, value in {
                "DATABASE_URL": role_url(runtime),
                "MIGRATION_DATABASE_URL": role_url(owner),
                "OPENLEG_APP_DB_ROLE": runtime,
                "OPENLEG_DB_PRIVILEGE_CHECK": "require",
                "OPENLEG_RELEASE_READ_ONLY": "0",
                "OPENLEG_SITE_RELEASE_ENABLED": "0",
                "APP_BASE_URL": "http://localhost",
                "SECRET_KEY": "testing-db-roles",
                "REDIS_URL": "memory://",
                "PATH": os.defpath,
            }.items():
                monkeypatch.setenv(key, value)
            monkeypatch.setattr(db, "DATABASE_URL", role_url(runtime))
            monkeypatch.setattr(db, "_connection_pool", None)
            monkeypatch.setattr(db, "_pool_pid", None)
            monkeypatch.setattr(db, "_db_initialized", False)
            try:
                yield admin_url, role_url(owner), role_url(runtime), owner, runtime
            finally:
                if db._connection_pool is not None:
                    db._connection_pool.closeall()
        finally:
            with admin.cursor() as cur:
                cur.execute(
                    sql.SQL("DROP DATABASE {} WITH (FORCE)").format(
                        sql.Identifier(name)
                    )
                )
                for role in (runtime, owner):
                    cur.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(role)))


def migrate():
    return subprocess.run(
        [sys.executable, "-m", "db_migrate"],
        capture_output=True,
        text=True,
        check=False,
    )


def test_owner_migration_enables_runtime_requests(split_database, monkeypatch):
    from app import create_app
    from tests.mail_queue_helpers import process_mail
    from tests.test_registration_contract import valid_data

    _, owner_url, _, owner, _ = split_database
    result = migrate()
    assert result.returncode == 0, result.stderr
    with closing(psycopg2.connect(owner_url)) as conn, conn, conn.cursor() as cur:
        cur.execute("SELECT tableowner FROM pg_tables WHERE tablename = 'buildings'")
        assert cur.fetchone() == (owner,)
        # Verify the migration owner's default grants on new objects.
        cur.execute("CREATE TABLE future_openleg_table (id BIGSERIAL PRIMARY KEY)")

    # The runtime starts and serves requests with only its own connection string.
    monkeypatch.delenv("MIGRATION_DATABASE_URL")
    monkeypatch.delenv("OPENLEG_APP_DB_ROLE")
    monkeypatch.setattr("email_utils.send_email", lambda *args, **kwargs: True)
    web = create_app({"TESTING": True}, load_environment=False)
    client = web.test_client()
    response = client.post("/api/register_anonymous", json=valid_data())
    assert response.status_code == 200, response.json
    assert process_mail(client) == {"sent": 1, "failed": 0, "total": 1}
    response = client.get("/api/stats/public")
    assert response.status_code == 200
    assert response.json["registrations_today"] == 1
    with db.get_connection() as conn, conn.cursor() as cur:
        cur.execute("INSERT INTO future_openleg_table DEFAULT VALUES RETURNING id")
        assert cur.fetchone()["id"] == 1
        cur.execute("UPDATE future_openleg_table SET id = 2 WHERE id = 1")
        cur.execute("DELETE FROM future_openleg_table WHERE id = 2")
        assert cur.rowcount == 1

    with pytest.raises(errors.InsufficientPrivilege):
        with db.get_connection() as conn, conn.cursor() as cur:
            cur.execute("DELETE FROM vnb_calculated_values_events")
    with (
        pytest.raises(errors.RaiseException, match="events are append-only"),
        closing(psycopg2.connect(owner_url)) as conn,
        conn,
        conn.cursor() as cur,
    ):
        cur.execute("DELETE FROM vnb_calculated_values_events")


@pytest.mark.parametrize(
    "statement",
    [
        "CREATE TABLE blocked (id integer)",
        "CREATE TEMP TABLE blocked (id integer)",
        "DROP TABLE buildings",
        "ALTER TABLE buildings ADD COLUMN blocked integer",
        "ALTER SEQUENCE meter_readings_id_seq RESTART WITH 5",
        "SELECT setval('meter_readings_id_seq', 5)",
        "UPDATE openleg_schema_revision SET revision = 99",
    ],
)
def test_runtime_cannot_change_schema(split_database, statement):
    _, _, runtime_url, _, _ = split_database
    result = migrate()
    assert result.returncode == 0, result.stderr
    with closing(psycopg2.connect(runtime_url)) as conn, conn.cursor() as cur:
        with pytest.raises(errors.InsufficientPrivilege):
            cur.execute(statement)


def test_runtime_cannot_grant_table_privileges(split_database):
    _, owner_url, runtime_url, _, _ = split_database
    result = migrate()
    assert result.returncode == 0, result.stderr
    with closing(psycopg2.connect(runtime_url)) as conn, conn, conn.cursor() as cur:
        # PostgreSQL issues a warning and skips the grant when a role has DML
        # rights but lacks the grant option.
        cur.execute("GRANT SELECT ON buildings TO PUBLIC")
    with closing(psycopg2.connect(owner_url)) as conn, conn.cursor() as cur:
        cur.execute("""
            SELECT grantee FROM pg_class, LATERAL aclexplode(relacl)
            WHERE oid = 'buildings'::regclass AND grantee = 0
        """)
        assert cur.fetchall() == []


@pytest.mark.parametrize("migrated", [False, True])
def test_runtime_reports_missing_migration(split_database, monkeypatch, migrated):
    from app import create_app

    _, owner_url, _, _, _ = split_database
    if migrated:
        result = migrate()
        assert result.returncode == 0, result.stderr
        with closing(psycopg2.connect(owner_url)) as conn, conn, conn.cursor() as cur:
            cur.execute("UPDATE openleg_schema_revision SET revision = 0")
    monkeypatch.delenv("MIGRATION_DATABASE_URL")
    monkeypatch.delenv("OPENLEG_APP_DB_ROLE")
    with pytest.raises(RuntimeError, match="Run python -m db_migrate"):
        create_app(load_environment=False)


@pytest.mark.parametrize("identity", ["superuser", "owner", "table_owner"])
@pytest.mark.parametrize("mode", ["warn", "require"])
def test_privilege_check_at_startup(
    split_database, monkeypatch, caplog, identity, mode
):
    from app import create_app

    admin_url, owner_url, runtime_url, _, runtime = split_database
    if identity == "table_owner":
        result = migrate()
        assert result.returncode == 0, result.stderr
        with closing(psycopg2.connect(admin_url)) as conn, conn, conn.cursor() as cur:
            cur.execute(
                sql.SQL(
                    "CREATE TABLE role_check_table (id integer); "
                    "ALTER TABLE role_check_table OWNER TO {}"
                ).format(sql.Identifier(runtime))
            )
    else:
        monkeypatch.delenv("MIGRATION_DATABASE_URL")
        monkeypatch.delenv("OPENLEG_APP_DB_ROLE")
    monkeypatch.setattr(
        db,
        "DATABASE_URL",
        {"superuser": admin_url, "owner": owner_url, "table_owner": runtime_url}[
            identity
        ],
    )
    if mode == "require":
        monkeypatch.setenv("OPENLEG_DB_PRIVILEGE_CHECK", mode)
        with pytest.raises(
            RuntimeError, match="runtime database role has elevated privileges"
        ):
            create_app(load_environment=False)
        assert db._connection_pool is None
    else:
        monkeypatch.delenv("OPENLEG_DB_PRIVILEGE_CHECK")
        assert (
            create_app(load_environment=False).test_client().get("/livez").status_code
            == 200
        )
        assert (
            "Security warning: OpenLEG runtime database role has elevated privileges"
            in caplog.text
        )


@pytest.mark.parametrize(
    "grant",
    [
        "GRANT TEMPORARY ON DATABASE {database} TO {role}",
        "GRANT CREATE ON DATABASE {database} TO {role}",
        "GRANT CREATE ON SCHEMA public TO {role}",
    ],
    ids=["database-temp", "database-create", "schema-create"],
)
@pytest.mark.parametrize("mode", ["warn", "require"])
def test_privilege_check_at_startup_with_set_role(
    split_database, monkeypatch, caplog, grant, mode
):
    from app import create_app

    admin_url, _, _, _, runtime = split_database
    result = migrate()
    assert result.returncode == 0, result.stderr
    role = sql.Identifier(f"{runtime}_ddl")
    database = sql.Identifier(urlsplit(admin_url).path.removeprefix("/"))
    monkeypatch.setenv("OPENLEG_DB_PRIVILEGE_CHECK", mode)
    with closing(psycopg2.connect(admin_url)) as admin, admin.cursor() as cur:
        with admin:
            cur.execute(sql.SQL("CREATE ROLE {}").format(role))
            cur.execute(sql.SQL(grant).format(database=database, role=role))
            cur.execute(
                sql.SQL("GRANT {} TO {} WITH SET TRUE, INHERIT FALSE").format(
                    role, sql.Identifier(runtime)
                )
            )
        try:
            if mode == "require":
                with pytest.raises(
                    RuntimeError, match="runtime database role has elevated privileges"
                ):
                    create_app(load_environment=False)
                assert db._connection_pool is None
            else:
                app = create_app(load_environment=False)
                assert app.test_client().get("/livez").status_code == 200
                assert (
                    "Security warning: OpenLEG runtime database role has elevated privileges"
                    in caplog.text
                )
        finally:
            with admin:
                cur.execute(sql.SQL("DROP OWNED BY {}").format(role))
                cur.execute(sql.SQL("DROP ROLE {}").format(role))


def test_enabled_locales_require_the_owner_to_migrate(split_database, monkeypatch):
    from app import create_app

    result = migrate()
    assert result.returncode == 0, result.stderr
    monkeypatch.setenv("OPENLEG_SITE_RELEASE_ENABLED", "1")
    with pytest.raises(RuntimeError, match="Run python -m db_migrate"):
        create_app(load_environment=False)
    result = migrate()
    assert result.returncode == 0, result.stderr
    assert (
        create_app(load_environment=False).test_client().get("/livez").status_code
        == 200
    )


def test_failed_grant_rolls_back_the_schema(split_database, monkeypatch):
    _, owner_url, _, _, _ = split_database
    monkeypatch.setenv("OPENLEG_APP_DB_ROLE", "missing_openleg_runtime")
    result = migrate()
    assert result.returncode != 0
    assert "missing_openleg_runtime" in result.stderr
    with closing(psycopg2.connect(owner_url)) as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT to_regclass('buildings'), to_regclass('openleg_schema_revision')"
        )
        assert cur.fetchone() == (None, None)


def test_restore_archive_route_advances_runtime_sequence(split_database, monkeypatch):
    from app import create_app

    _, owner_url, _, owner, runtime = split_database
    result = migrate()
    assert result.returncode == 0, result.stderr
    monkeypatch.delenv("MIGRATION_DATABASE_URL")
    monkeypatch.delenv("OPENLEG_APP_DB_ROLE")
    monkeypatch.setenv("ADMIN_TOKEN", "synthetic-archive-admin")
    client = create_app({"TESTING": True}, load_environment=False).test_client()

    founder = "archive-founder"
    assert db.save_building(
        founder,
        "archive@example.invalid",
        {"address": "Synthetic archive 1", "lat": 47.2, "lon": 8.2},
        {},
        verified=True,
    )
    cid = db.create_community_record("Synthetic LEG", founder, "simple", "")
    assert cid
    with closing(psycopg2.connect(owner_url)) as conn, conn, conn.cursor() as cur:
        cur.execute("""
            INSERT INTO meter_readings (id, building_id, timestamp, consumption_kwh)
            VALUES (100, 'archive-founder', '2026-01-01', 1)
        """)
        cur.execute("CREATE TABLE unrelated (id BIGSERIAL PRIMARY KEY)")
        cur.execute("INSERT INTO unrelated VALUES (100)")
    with client.session_transaction() as session:
        session["dashboard_building_id"] = founder
        session["dashboard_csrf_token"] = "csrf"
    path = f"/leg/community/{cid}/archive"
    exported = client.get(path)
    assert exported.status_code == 200
    with closing(psycopg2.connect(owner_url)) as conn, conn, conn.cursor() as cur:
        cur.execute("DELETE FROM meter_readings WHERE id = 100")

    for action in ("dry-run", "restore"):
        response = client.post(
            f"{path}/{action}",
            headers={"X-Admin-Token": "synthetic-archive-admin"},
            data={
                "csrf_token": "csrf",
                "archive": (io.BytesIO(exported.data), "archive.json"),
            },
        )
        assert response.status_code == 200, response.json
        assert response.json["valid"]
    assert response.json["restored"]

    assert client.get(path).data == exported.data
    with db.get_connection() as conn, conn.cursor() as cur:
        cur.execute("""
            INSERT INTO meter_readings (building_id, timestamp, consumption_kwh)
            VALUES ('archive-founder', '2026-01-02', 1) RETURNING id
        """)
        assert cur.fetchone()["id"] == 101

    # The owner function ignores sequences outside the archive even if named
    # by its caller. New tables use the owner's default runtime grants.
    with db.get_connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT public.openleg_archive_sequences(ARRAY['unrelated'], true)")
        cur.execute("INSERT INTO unrelated DEFAULT VALUES RETURNING id")
        assert cur.fetchone()["id"] == 1
    with closing(psycopg2.connect(owner_url)) as conn, conn, conn.cursor() as cur:
        cur.execute("""
            SELECT pg_get_userbyid(a.grantee)
            FROM pg_proc p, LATERAL aclexplode(p.proacl) AS a
            WHERE p.oid = 'public.openleg_archive_sequences(text[], boolean, jsonb)'::regprocedure
              AND a.privilege_type = 'EXECUTE'
        """)
        assert {name for (name,) in cur.fetchall()} == {owner, runtime}


@pytest.mark.parametrize("marker", ["absent", "stale", "empty"])
def test_read_only_owner_allows_only_unversioned_legacy_schema(
    split_database, monkeypatch, marker
):
    from app import create_app

    _, owner_url, _, _, _ = split_database
    result = migrate()
    assert result.returncode == 0, result.stderr
    with closing(psycopg2.connect(owner_url)) as conn, conn, conn.cursor() as cur:
        cur.execute(
            {
                "absent": "DROP TABLE openleg_schema_revision",
                "stale": "UPDATE openleg_schema_revision SET revision = 0",
                "empty": "DELETE FROM openleg_schema_revision",
            }[marker]
        )
    monkeypatch.delenv("MIGRATION_DATABASE_URL")
    monkeypatch.delenv("OPENLEG_APP_DB_ROLE")
    monkeypatch.setenv("OPENLEG_DB_PRIVILEGE_CHECK", "warn")
    monkeypatch.setenv("OPENLEG_RELEASE_READ_ONLY", "1")
    monkeypatch.setattr(db, "DATABASE_URL", owner_url)
    if marker == "absent":
        assert (
            create_app(load_environment=False).test_client().get("/livez").status_code
            == 200
        )
    else:
        with pytest.raises(RuntimeError, match="Run python -m db_migrate"):
            create_app(load_environment=False)


def test_migration_restores_connect(split_database):
    _, owner_url, runtime_url, _, runtime = split_database
    result = migrate()
    assert result.returncode == 0, result.stderr
    with closing(psycopg2.connect(owner_url)) as conn, conn, conn.cursor() as cur:
        cur.execute("SELECT current_database()")
        (name,) = cur.fetchone()
        cur.execute(
            sql.SQL("REVOKE CONNECT ON DATABASE {} FROM PUBLIC, {}").format(
                sql.Identifier(name), sql.Identifier(runtime)
            )
        )
    with pytest.raises(
        psycopg2.OperationalError, match="permission denied for database"
    ):
        psycopg2.connect(runtime_url)

    result = migrate()
    assert result.returncode == 0, result.stderr
    with closing(psycopg2.connect(runtime_url)):
        pass


@pytest.mark.parametrize(
    "privilege, target, grantee",
    [
        ("CREATE", "database", "runtime"),
        ("TEMPORARY", "database", "PUBLIC"),
        ("CREATE", "schema", "runtime"),
    ],
)
def test_require_rejects_effective_creation_privileges(
    split_database, privilege, target, grantee
):
    from app import create_app

    _, owner_url, runtime_url, _, runtime = split_database
    result = migrate()
    assert result.returncode == 0, result.stderr
    with closing(psycopg2.connect(owner_url)) as conn, conn, conn.cursor() as cur:
        cur.execute("SELECT current_database()")
        (name,) = cur.fetchone()
        cur.execute(
            sql.SQL("GRANT {} ON {} {} TO {}").format(
                sql.SQL(privilege),
                sql.SQL(target),
                sql.Identifier(name if target == "database" else "public"),
                sql.SQL("PUBLIC") if grantee == "PUBLIC" else sql.Identifier(runtime),
            )
        )
    with pytest.raises(
        RuntimeError, match="runtime database role has elevated privileges"
    ):
        create_app(load_environment=False)

    result = migrate()
    assert result.returncode == 0, result.stderr
    with closing(psycopg2.connect(runtime_url)) as conn, conn, conn.cursor() as cur:
        if target == "database":
            cur.execute(
                "SELECT has_database_privilege(current_database(), %s)", (privilege,)
            )
        else:
            cur.execute("SELECT has_schema_privilege('public', %s)", (privilege,))
        assert cur.fetchone() == (grantee == "PUBLIC",)


def test_runtime_can_record_analytics_without_reading_or_rewriting_log(split_database):
    _, owner_url, _, _, runtime = split_database
    result = migrate()
    assert result.returncode == 0, result.stderr
    # Simulate an existing install that received the original blanket grants.
    with closing(psycopg2.connect(owner_url)) as conn, conn, conn.cursor() as cur:
        cur.execute(
            sql.SQL("GRANT SELECT, UPDATE, DELETE ON analytics_events TO {}").format(
                sql.Identifier(runtime)
            )
        )
    result = migrate()
    assert result.returncode == 0, result.stderr
    assert db.init_db()
    assert db.track_event("synthetic_event", data={"origin": "runtime"})
    for statement in (
        "SELECT * FROM analytics_events",
        "UPDATE analytics_events SET event_type = 'rewritten'",
        "DELETE FROM analytics_events",
    ):
        with (
            pytest.raises(errors.InsufficientPrivilege),
            db.get_connection() as conn,
            conn.cursor() as cur,
        ):
            cur.execute(statement)
    with closing(psycopg2.connect(owner_url)) as conn, conn, conn.cursor() as cur:
        cur.execute("SELECT event_type, data FROM analytics_events")
        assert cur.fetchall() == [("synthetic_event", {"origin": "runtime"})]


def test_runtime_can_write_metering_billing_and_advisory_history(
    split_database, tmp_path, monkeypatch
):
    from billing_approval import approve_billing_period
    from sandbox_metering_fixtures import RECEIVER_EIC
    from sandbox_seed import PERSONAS, seed_village
    from store.billing import cancel_invoice
    from tests.test_advisories_domain import entry

    result = migrate()
    assert result.returncode == 0, result.stderr
    assert db.init_db()
    monkeypatch.setenv("SDAT_E66_RECEIVER_EIC", RECEIVER_EIC)
    assert set(seed_village(db, tmp_path)) == {persona[0] for persona in PERSONAS}
    with db.get_connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT status FROM vnb_calculated_values_deliveries")
        assert cur.fetchone()["status"] == "accepted"
        cur.execute("SELECT id, community_id, status FROM billing_periods")
        period = cur.fetchone()
        assert period["status"] == "draft"

    invoices = approve_billing_period(period["id"], period["community_id"])
    assert invoices
    cancelled = cancel_invoice(
        invoices[0]["id"],
        period["community_id"],
        "sonnwil-neighbour",
        "Synthetic lifecycle event",
    )
    assert cancelled["lifecycle_state"] == "cancelled"

    draft = db.create_advisory(entry())
    revised = db.append_advisory_revision(
        draft["advisory_id"],
        entry(source_revision="2.0", change_note="Updated synthetic record"),
    )
    assert revised["revision"] == 2


def test_runtime_can_record_and_expire_telemetry_audit_events(split_database):
    from datetime import UTC, datetime, timedelta
    from uuid import uuid4

    from psycopg2.extras import Json

    from store.telemetry import cleanup
    from telemetry_audit import _AuditWorker

    result = migrate()
    assert result.returncode == 0, result.stderr
    assert db.init_db()
    worker = _AuditWorker()
    now = datetime.now(UTC)
    rows = [
        (
            when,
            "test_audit",
            "allow",
            None,
            None,
            None,
            None,
            None,
            None,
            "",
            Json({}),
            str(uuid4()),
        )
        for when in (now - timedelta(days=91), now)
    ]
    try:
        worker._write(rows)
        worker._write(rows)
    finally:
        if worker.connection is not None:
            worker.connection.close()
    assert cleanup()["audit_events_deleted"] == 1
    with db.get_connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT event_uuid FROM telemetry_audit_events")
        assert [str(row["event_uuid"]) for row in cur.fetchall()] == [rows[1][-1]]
    with (
        pytest.raises(errors.InsufficientPrivilege),
        db.get_connection() as conn,
        conn.cursor() as cur,
    ):
        cur.execute("UPDATE telemetry_audit_events SET decision = 'deny'")


def test_runtime_can_write_e66_configuration_and_rejections(split_database):
    from store.sdat_ingestion import check_sdat_party_eics
    from tests.sdat_import_helpers import OTHER_EIC, RECEIVER_EIC, SENDER_EIC

    result = migrate()
    assert result.returncode == 0, result.stderr
    assert db.init_db()
    assert db.seed_default_tenant()
    assert db.set_sdat_sender_eics("zurich", [SENDER_EIC], actor="synthetic-admin")
    with db.get_connection() as conn, conn.cursor() as cur:
        failure = check_sdat_party_eics(
            ["zurich"],
            territory="zurich",
            document={
                "sender_id": OTHER_EIC,
                "receiver_id": RECEIVER_EIC,
                "document_id": "synthetic-document",
                "admitted_content_sha256": "a" * 64,
            },
            connection=conn,
            expected_receiver=RECEIVER_EIC,
        )
        assert failure == ("eic_rejected", "sender_mismatch")
        cur.execute("""
            SELECT sender.actor, rejected.reason
            FROM sdat_e66_rejections AS rejected
            JOIN sdat_e66_sender_changes AS sender ON sender.id = rejected.sender_change_id
        """)
        assert cur.fetchall() == [
            {"actor": "synthetic-admin", "reason": "sender_mismatch"}
        ]

    for table in ("sdat_e66_sender_changes", "sdat_e66_rejections"):
        with (
            pytest.raises(errors.InsufficientPrivilege),
            db.get_connection() as conn,
            conn.cursor() as cur,
        ):
            cur.execute(sql.SQL("DELETE FROM {}").format(sql.Identifier(table)))


def test_runtime_can_issue_rotate_and_audit_utility_intake(split_database):
    result = migrate()
    assert result.returncode == 0, result.stderr
    assert db.init_db()
    assert db.seed_default_tenant()
    assert db.save_utility_client("grid", "Synthetic grid", "grid@example.org")
    credential = db.create_utility_intake_credential(
        "grid",
        "zurich",
        ["metering:e66"],
        key_id="1" * 16,
        secret_hash="a" * 64,
        created_by="synthetic-admin",
    )
    replacement = db.rotate_utility_intake_credential(
        "1" * 16,
        client_id="grid",
        new_key_id="2" * 16,
        new_secret_hash="b" * 64,
        actor="utility:grid",
    )
    assert replacement["rotated_from"] == credential["id"]
    db.record_utility_intake(replacement, "metering:e66", "received", None, "c" * 64)
    db.record_utility_intake(replacement, "metering:e66", "completed", 201, "c" * 64)
    assert db.revoke_utility_intake_credential("2" * 16, revoked_by="test")
    assert [
        event["outcome_status"]
        for event in db.list_utility_intake_events(replacement["id"])
    ] == [201, None]

    for statement in (
        "DELETE FROM utility_intake_credentials",
        "DELETE FROM utility_intake_events",
        "UPDATE utility_intake_events SET outcome_status = 200",
    ):
        with (
            pytest.raises(errors.InsufficientPrivilege),
            db.get_connection() as conn,
            conn.cursor() as cur,
        ):
            cur.execute(statement)


def test_owner_can_reapply_release_schema_and_runtime_can_review_claims(split_database):
    from store.schema_migrations import SCHEMA_REVISION

    _, owner_url, _, _, _ = split_database
    result = migrate()
    assert result.returncode == 0, result.stderr
    assert db.init_db()
    email = "claim@example.ch"
    claim_id = db.submit_municipality_claim(
        261, "Synthetic municipality", email, population=100
    )
    assert claim_id
    reviewed = db.review_municipality_claim(
        claim_id, approve=True, reviewed_by="synthetic-admin"
    )
    assert reviewed["email"] == email
    with (
        pytest.raises(errors.InsufficientPrivilege),
        db.get_connection() as conn,
        conn.cursor() as cur,
    ):
        cur.execute("DELETE FROM municipality_claims")

    # Force the migration helpers to run again, rather than just refreshing grants.
    with closing(psycopg2.connect(owner_url)) as conn, conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE openleg_schema_revision SET revision = %s", (SCHEMA_REVISION - 1,)
        )
    result = migrate()
    assert result.returncode == 0, result.stderr
    with closing(psycopg2.connect(owner_url)) as conn, conn.cursor() as cur:
        cur.execute("SELECT revision FROM openleg_schema_revision")
        assert cur.fetchone() == (SCHEMA_REVISION,)
    assert (
        db.get_approved_municipality_claims_by_email(email, strict=True)[0][
            "approved_claim_id"
        ]
        == claim_id
    )


@pytest.mark.parametrize(
    ("action", "decision", "published_total"),
    [("release", "released", 40), ("discard", "discarded", 25)],
)
def test_runtime_can_review_public_data_hold(
    split_database, monkeypatch, action, decision, published_total
):
    import email_utils
    import public_data

    result = migrate()
    assert result.returncode == 0, result.stderr
    assert db.init_db()
    monkeypatch.setattr(email_utils, "send_email", lambda *args, **kwargs: True)

    bfs, year = 99971, 2026
    tariff = {
        "bfs_number": bfs,
        "year": year,
        "category": "H4",
        "total_rp_kwh": 25,
    }
    assert public_data.backfill_elcom(bfs, year, [tariff]) == (1, None)
    tariff["total_rp_kwh"] = 40
    saved, hold = public_data.backfill_elcom(bfs, year, [tariff])
    assert saved == 0
    assert hold["source"] == "elcom"
    batch_id = hold["id"]
    assert db.read_public_data_payload(batch_id) == [tariff]
    assert db.get_elcom_tariffs(bfs, year)[0]["total_rp_kwh"] == 25

    assert public_data.review_held_batch(batch_id, action, "synthetic-operator") == "ok"
    assert db.get_elcom_tariffs(bfs, year)[0]["total_rp_kwh"] == published_total
    assert db.read_public_data_payload(batch_id) is None
    with db.public_data_transaction() as cur:
        reviewed = db.get_public_data_hold(cur, batch_id, lock=True)
        assert reviewed["decision"] == decision
        assert reviewed["reviewed_by"] == "synthetic-operator"
        assert reviewed["delivery_id"]
        assert reviewed["alert_sent"]
        assert reviewed["alert_attempts"] == 1

    with (
        pytest.raises(errors.InsufficientPrivilege),
        db.public_data_transaction() as cur,
    ):
        cur.execute("DELETE FROM public_data_holds WHERE id = %s", (batch_id,))
