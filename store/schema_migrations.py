# SPDX-License-Identifier: AGPL-3.0-or-later
"""Coordinate schema changes and check the runtime connection's privileges."""

import logging
import os

from psycopg2 import errors, sql
from psycopg2.extensions import cursor

from locale_policy import extended_locales_enabled
from store.schema import create_tables

logger = logging.getLogger(__name__)

# Increment when changing schema DDL or a migration backfill, including in
# create_tables helpers. A revision is recorded in the same transaction as DDL.
SCHEMA_REVISION = 1
REVISION_TABLE = "openleg_schema_revision"
MIGRATION_REQUIRED = (
    "OpenLEG database schema is missing or behind. "
    "Run python -m db_migrate with the database owner credentials before starting OpenLEG."
)


class DatabaseStartupError(RuntimeError):
    """A database configuration error that prevents OpenLEG from starting."""


def _revision_table(namespace):
    return sql.Identifier(namespace, REVISION_TABLE)


def _schema_current(cur, namespace):
    table = _revision_table(namespace)
    cur.execute("SELECT to_regclass(%s)", (table.as_string(cur),))
    if cur.fetchone()[0] is None:
        return False
    cur.execute(
        sql.SQL("SELECT revision, extended_locales FROM {} WHERE singleton").format(
            table
        )
    )
    row = cur.fetchone()
    if row is None:
        return False
    revision, extended_locales = row
    return revision >= SCHEMA_REVISION and (
        extended_locales or not extended_locales_enabled()
    )


def _grant_runtime(cur, namespace, role):
    identifiers = {"schema": sql.Identifier(namespace), "role": sql.Identifier(role)}
    for statement in (
        "GRANT USAGE ON SCHEMA {schema} TO {role}",
        "GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA {schema} TO {role}",
        "GRANT USAGE, SELECT, UPDATE ON ALL SEQUENCES IN SCHEMA {schema} TO {role}",
        (
            "ALTER DEFAULT PRIVILEGES IN SCHEMA {schema} "
            "GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO {role}"
        ),
        (
            "ALTER DEFAULT PRIVILEGES IN SCHEMA {schema} "
            "GRANT USAGE, SELECT, UPDATE ON SEQUENCES TO {role}"
        ),
    ):
        cur.execute(sql.SQL(statement).format(**identifiers))
    # The runtime can see the migration marker but cannot change it.
    cur.execute(
        sql.SQL("REVOKE INSERT, UPDATE, DELETE ON {} FROM {}").format(
            _revision_table(namespace), identifiers["role"]
        )
    )
    # Application-defined functions are trigger-only. PostgreSQL checks EXECUTE
    # when the owner installs the trigger, not when the runtime writes a row.
    cur.execute(
        sql.SQL("REVOKE EXECUTE ON ALL FUNCTIONS IN SCHEMA {} FROM PUBLIC").format(
            identifiers["schema"]
        )
    )
    cur.execute("ALTER DEFAULT PRIVILEGES REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC")


def apply_migrations(conn, namespace, *, app_role=""):
    """Apply DDL and grants atomically under a database-local advisory lock."""
    with conn.cursor(cursor_factory=cursor) as cur:
        cur.execute(
            "SELECT pg_advisory_xact_lock(hashtext('openleg-schema-migrations'))"
        )
        if not _schema_current(cur, namespace):
            create_tables(conn)
            table = _revision_table(namespace)
            cur.execute(
                sql.SQL("""
                    CREATE TABLE IF NOT EXISTS {} (
                        singleton BOOLEAN PRIMARY KEY DEFAULT TRUE CHECK (singleton),
                        revision INTEGER NOT NULL,
                        extended_locales BOOLEAN NOT NULL
                    )
                """).format(table)
            )
            cur.execute(
                sql.SQL("""
                    INSERT INTO {} AS marker (revision, extended_locales) VALUES (%s, %s)
                    ON CONFLICT (singleton) DO UPDATE SET
                        revision = GREATEST(marker.revision, EXCLUDED.revision),
                        extended_locales = marker.extended_locales OR EXCLUDED.extended_locales
                """).format(table),
                (SCHEMA_REVISION, extended_locales_enabled()),
            )
        if app_role:
            _grant_runtime(cur, namespace, app_role)


def _check_runtime_privileges(cur, namespace):
    mode = os.getenv("OPENLEG_DB_PRIVILEGE_CHECK", "warn")
    if mode not in {"warn", "require"}:
        raise DatabaseStartupError(
            "OPENLEG_DB_PRIVILEGE_CHECK must be warn or require."
        )
    cur.execute(
        """
        SELECT
            EXISTS (
                SELECT FROM pg_roles
                WHERE rolsuper AND pg_has_role(oid, 'SET')
            ) AS superuser,
            EXISTS (
                SELECT FROM pg_namespace
                WHERE nspname = %s
                  AND (pg_has_role(nspowner, 'USAGE') OR pg_has_role(nspowner, 'SET'))
                UNION ALL
                SELECT FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
                WHERE n.nspname = %s AND c.relkind IN ('r', 'p', 'v', 'm', 'S', 'f')
                  AND (pg_has_role(c.relowner, 'USAGE') OR pg_has_role(c.relowner, 'SET'))
            ) AS owns_objects,
            has_schema_privilege(%s, 'CREATE') AS schema_create
        """,
        (namespace, namespace, namespace),
    )
    superuser, owns_objects, schema_create = cur.fetchone()
    if superuser or owns_objects or schema_create:
        message = (
            "OpenLEG runtime database role has elevated privileges "
            "(superuser, object ownership or schema CREATE). "
            "Use a separate runtime role with DML privileges."
        )
        if mode == "require":
            raise DatabaseStartupError(message)
        logger.warning("[DB] Security warning: %s", message)
    return schema_create


def migration_namespace(conn):
    with conn.cursor(cursor_factory=cursor) as cur:
        cur.execute("SELECT current_schema()")
        (namespace,) = cur.fetchone()
    if namespace is None:
        raise DatabaseStartupError(
            "OpenLEG database role has no usable schema in its search_path."
        )
    return namespace


def prepare_runtime(conn, *, read_only):
    namespace = migration_namespace(conn)
    split = os.getenv("MIGRATION_DATABASE_URL") or os.getenv("OPENLEG_APP_DB_ROLE")
    try:
        with conn.cursor(cursor_factory=cursor) as cur:
            can_create = _check_runtime_privileges(cur, namespace)
            # Legacy release validation can read an owner-migrated database
            # from before the revision marker existed.
            if (read_only and can_create and not split) or _schema_current(
                cur, namespace
            ):
                return
        if read_only or split or not can_create:
            raise DatabaseStartupError(MIGRATION_REQUIRED)
        apply_migrations(conn, namespace)
    except errors.InsufficientPrivilege as exc:
        raise DatabaseStartupError(MIGRATION_REQUIRED) from exc
