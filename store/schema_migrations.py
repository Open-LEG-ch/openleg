# SPDX-License-Identifier: AGPL-3.0-or-later
"""Coordinate schema changes and check the runtime connection's privileges."""

import logging
import os

from psycopg2 import errors, sql
from psycopg2.extensions import cursor

from community_archive import ARCHIVE_SEQUENCE_FUNCTION
from locale_policy import extended_locales_enabled
from store.schema import create_tables

logger = logging.getLogger(__name__)

# Increment when changing schema DDL or a migration backfill, including in
# create_tables helpers. A revision is recorded in the same transaction as DDL.
SCHEMA_REVISION = 10
REVISION_TABLE = "openleg_schema_revision"
MIGRATION_REQUIRED = (
    "OpenLEG database schema is missing or behind. "
    "Run python -m db_migrate with the database owner credentials before starting OpenLEG."
)


# Unlisted tables get SELECT, INSERT, UPDATE, DELETE. Keep this list aligned
# with writes, archive export/restore, and the privileges that locks require.
_DENIED_TABLE_PRIVILEGES = {
    "SELECT, INSERT, UPDATE, DELETE": ("street_stats", "webhooks"),
    "INSERT, UPDATE, DELETE": (
        REVISION_TABLE,
        "eligible_metering_point_readings",
        "verified_interest",
    ),
    "SELECT, UPDATE, DELETE": (
        "analytics_events",
        "contact_request_events",
        "verein_meetup_revisions",
    ),
    "UPDATE, DELETE": (
        "advisory_publications",
        "advisory_revisions",
        "advisory_source_reviews",
        "api_clients",
        "api_usage",
        "bank_statement_imports",
        "bank_statement_uploads",
        "billing_line_items",
        "community_documents",
        "community_role_events",
        "contact_case_events",
        "contact_case_messages",
        "invoice_corrections",
        "invoice_lifecycle_events",
        "invoice_query_events",
        "invoice_query_messages",
        "lea_reports",
        "operator_events",
        "ops_snapshots",
        "referrals",
        "sdat_e66_rejections",
        "sdat_e66_sender_changes",
        "sdat_ingestion_runs",
        "utility_intake_events",
        "verein_dues_receipts",
        "verein_events",
        "verein_finance_sources",
        "vnb_calculated_values_deliveries",
        "vnb_calculated_values_events",
        "vnb_mutation_events",
        "vnb_process_facts",
    ),
    "UPDATE": (
        "oauth_codes",
        "operator_api_usage",
        "sdat_veracity_flags",
        "telemetry_audit_events",
        "telemetry_samples",
        "telemetry_shares",
        "verein_applicant_access",
        "verein_applicant_sessions",
        "verein_sessions",
    ),
    "DELETE": (
        # PostgreSQL requires UPDATE for these row locks and explicit table locks.
        "advisory_catalog",
        "advisory_review_policies",
        "correspondence_log",
        "invoices",
        "leg_signature_receipts",
        # These tables also receive updates or use INSERT ... ON CONFLICT UPDATE.
        "agent_confirmation_requests",
        "bank_statement_entries",
        "billing_periods",
        "billing_tariffs",
        "cluster_info",
        "clusters",
        "communities",
        "community_batteries",
        "community_members",
        "consents",
        "contact_requests",
        "dashboard_access_tokens",
        "data_consents",
        "elcom_tariffs",
        "equipment_advisory_actions",
        "invoice_delivery_jobs",
        "invoice_queries",
        "leg_registry",
        "meter_readings",
        "metering_point_readings",
        "metering_points",
        "municipalities",
        "municipality_claims",
        "municipality_access_tokens",
        "municipality_profiles",
        "municipality_pv_panel",
        "oauth_grants",
        "oauth_refresh_tokens",
        "operator_api_clients",
        "operator_webhook_deliveries",
        "public_data_holds",
        "sdat_imports",
        "sdat_ingestion_schedules",
        "sdat_replies",
        "sonnendach_municipal",
        "utility_clients",
        "utility_intake_credentials",
        "verein_applications",
        "verein_dues",
        "verein_finance_reports",
        "verein_meetups",
        "verein_member_requests",
        "verein_members",
        "verein_notifications",
        "verein_payment_profiles",
        "verein_reviewers",
        "vnb_mutation_cases",
        "vnb_process_entries",
        "vnb_submission_cases",
        "white_label_configs",
    ),
}


class DatabaseStartupError(RuntimeError):
    """A database configuration error that prevents OpenLEG from starting."""


def _revision_table(namespace):
    return sql.Identifier(namespace, REVISION_TABLE)


def _schema_current(cur, namespace, *, allow_unversioned=False):
    table = _revision_table(namespace)
    cur.execute("SELECT to_regclass(%s)", (table.as_string(cur),))
    if cur.fetchone()[0] is None:
        return allow_unversioned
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
    cur.execute("SELECT current_database()")
    (database,) = cur.fetchone()
    identifiers = {
        "database": sql.Identifier(database),
        "schema": sql.Identifier(namespace),
        "role": sql.Identifier(role),
    }
    for statement in (
        "GRANT CONNECT ON DATABASE {database} TO {role}",
        "REVOKE CREATE, TEMPORARY ON DATABASE {database} FROM {role}",
        "GRANT USAGE ON SCHEMA {schema} TO {role}",
        "REVOKE CREATE ON SCHEMA {schema} FROM {role}",
        "GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA {schema} TO {role}",
        "GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA {schema} TO {role}",
        "REVOKE UPDATE ON ALL SEQUENCES IN SCHEMA {schema} FROM {role}",
        (
            "ALTER DEFAULT PRIVILEGES IN SCHEMA {schema} "
            "GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO {role}"
        ),
        (
            "ALTER DEFAULT PRIVILEGES IN SCHEMA {schema} "
            "GRANT USAGE, SELECT ON SEQUENCES TO {role}"
        ),
        (
            "ALTER DEFAULT PRIVILEGES IN SCHEMA {schema} "
            "REVOKE UPDATE ON SEQUENCES FROM {role}"
        ),
    ):
        cur.execute(sql.SQL(statement).format(**identifiers))
    cur.execute(
        "SELECT has_database_privilege(%s, current_database(), 'CONNECT')", (role,)
    )
    if not cur.fetchone()[0]:
        raise DatabaseStartupError(
            f"OpenLEG migration could not grant CONNECT to runtime role {role}."
        )
    for privileges, tables in _DENIED_TABLE_PRIVILEGES.items():
        cur.execute(
            sql.SQL("REVOKE {} ON TABLE {} FROM {}").format(
                sql.SQL(privileges),
                sql.SQL(", ").join(
                    sql.Identifier(namespace, table) for table in tables
                ),
                identifiers["role"],
            )
        )
    # Trigger execution is checked at trigger creation. The archive restore
    # function is the only application-defined function the runtime calls.
    cur.execute(
        sql.SQL("REVOKE EXECUTE ON ALL FUNCTIONS IN SCHEMA {} FROM PUBLIC").format(
            identifiers["schema"]
        )
    )
    cur.execute("ALTER DEFAULT PRIVILEGES REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC")
    if namespace == "public":
        cur.execute(
            sql.SQL("GRANT EXECUTE ON FUNCTION {} TO {}").format(
                sql.SQL(ARCHIVE_SEQUENCE_FUNCTION), identifiers["role"]
            )
        )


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
            has_schema_privilege(%s, 'CREATE') AS schema_create,
            EXISTS (
                SELECT FROM pg_roles
                WHERE (rolname = current_user OR pg_has_role(session_user, oid, 'SET'))
                  AND (
                      has_schema_privilege(oid, %s, 'CREATE')
                      OR has_database_privilege(oid, current_database(), 'CREATE, TEMPORARY')
                  )
            ) AS creation_privileges
        """,
        (namespace, namespace, namespace, namespace),
    )
    superuser, owns_objects, schema_create, creation_privileges = cur.fetchone()
    if any((superuser, owns_objects, creation_privileges)):
        message = (
            "OpenLEG runtime database role has elevated privileges "
            "(superuser, object ownership, schema CREATE or database CREATE/TEMPORARY). "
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
            if _schema_current(
                cur, namespace, allow_unversioned=read_only and can_create and not split
            ):
                return
        if read_only or split or not can_create:
            raise DatabaseStartupError(MIGRATION_REQUIRED)
        apply_migrations(conn, namespace)
    except errors.InsufficientPrivilege as exc:
        raise DatabaseStartupError(MIGRATION_REQUIRED) from exc
