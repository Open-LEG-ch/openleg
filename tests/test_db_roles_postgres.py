# SPDX-License-Identifier: AGPL-3.0-or-later
"""Exercise database ownership and runtime grants against PostgreSQL."""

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
    monkeypatch.setattr("app.send_confirmation_email", lambda *args, **kwargs: None)
    web = create_app({"TESTING": True}, load_environment=False)
    client = web.test_client()
    response = client.post("/api/register_anonymous", json=valid_data())
    assert response.status_code == 200, response.json
    response = client.get("/api/stats/public")
    assert response.status_code == 200
    assert response.json["registrations_today"] == 1
    with db.get_connection() as conn, conn.cursor() as cur:
        cur.execute("INSERT INTO future_openleg_table DEFAULT VALUES RETURNING id")
        assert cur.fetchone()["id"] == 1
        cur.execute("UPDATE future_openleg_table SET id = 2 WHERE id = 1")
        cur.execute("DELETE FROM future_openleg_table WHERE id = 2")
        assert cur.rowcount == 1

    with pytest.raises(errors.RaiseException, match="events are append-only"):
        with db.get_connection() as conn, conn.cursor() as cur:
            cur.execute("DELETE FROM vnb_calculated_values_events")


@pytest.mark.parametrize(
    "statement",
    [
        "CREATE TABLE blocked (id integer)",
        "CREATE TEMP TABLE blocked (id integer)",
        "DROP TABLE buildings",
        "ALTER TABLE buildings ADD COLUMN blocked integer",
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
