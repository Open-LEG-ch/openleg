# SPDX-License-Identifier: AGPL-3.0-or-later
"""Database schema creation and inline migrations."""

import logging
from contextlib import nullcontext

from psycopg2.extras import RealDictCursor

from community_archive import install_archive_sequence_function
from locale_policy import extended_locales_enabled
from store import (
    advisories,
    contact_case,
    contact_request,
    equipment,
    metering,
    municipality,
    public_data,
    telemetry,
    verein,
    verein_finance,
    verein_meetups,
    verein_payments,
)

logger = logging.getLogger(__name__)

_READING_PROVENANCE_BATCH_SIZE = 10_000
_SCHEMA_LOCK_TIMEOUT = "2s"
_SCHEMA_LOCK_ATTEMPTS = 5


def _get_connection():
    import database

    return database.get_connection()


def _set_schema_lock_timeout(cur):
    cur.execute("SELECT set_config('lock_timeout', %s, true)", (_SCHEMA_LOCK_TIMEOUT,))


def _lock_sdat_schema(cur):
    _set_schema_lock_timeout(cur)
    metering.lock_sdat_schema(cur)


def _has_columns(cur, table, *columns):
    cur.execute(
        """
        SELECT count(*) = %s AS ready FROM pg_attribute
        WHERE attrelid = %s::regclass AND attname = ANY(%s) AND NOT attisdropped
        """,
        (len(columns), table, list(columns)),
    )
    return cur.fetchone()["ready"]


def _create_base_schema(connection=None):
    with _get_connection() if connection is None else nullcontext(connection) as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            # Imports take the shared gate before any table locks. Base DDL
            # also touches buildings and communities, so take our gate first.
            _lock_sdat_schema(cur)
            # Users/Buildings table
            cur.execute("""
                CREATE TABLE IF NOT EXISTS buildings (
                    building_id VARCHAR(64) PRIMARY KEY,
                    email VARCHAR(255) NOT NULL,
                    phone VARCHAR(32),
                    address TEXT NOT NULL,
                    lat DECIMAL(10, 7) NOT NULL,
                    lon DECIMAL(10, 7) NOT NULL,
                    plz VARCHAR(10),
                    building_type VARCHAR(64),
                    annual_consumption_kwh DECIMAL(12, 2),
                    potential_pv_kwp DECIMAL(8, 2),
                    registered_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    verified BOOLEAN DEFAULT FALSE,
                    verified_at TIMESTAMP,
                    user_type VARCHAR(20) DEFAULT 'anonymous',
                    referrer_id VARCHAR(64),
                    referral_code VARCHAR(32) UNIQUE,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    city_id VARCHAR(64) DEFAULT 'zurich',
                    bfs_number INTEGER,
                    municipality_name VARCHAR(255),
                    canton VARCHAR(2),
                    roles JSONB NOT NULL DEFAULT '[]',
                    has_solar BOOLEAN,
                    verification_revision BIGINT NOT NULL DEFAULT 0
                )
            """)

            cur.execute("""
                ALTER TABLE buildings
                    ADD COLUMN IF NOT EXISTS bfs_number INTEGER,
                    ADD COLUMN IF NOT EXISTS municipality_name VARCHAR(255),
                    ADD COLUMN IF NOT EXISTS canton VARCHAR(2),
                    ADD COLUMN IF NOT EXISTS roles JSONB NOT NULL DEFAULT '[]',
                    ADD COLUMN IF NOT EXISTS has_solar BOOLEAN,
                    ADD COLUMN IF NOT EXISTS verification_revision BIGINT NOT NULL DEFAULT 0,
                    ADD COLUMN IF NOT EXISTS verification_requested_at TIMESTAMP
            """)

            cur.execute("""
                CREATE INDEX IF NOT EXISTS idx_buildings_bfs_verified
                ON buildings (bfs_number, verified)
            """)

            # Missing legacy profile identities get fresh random tokens for future
            # billing. Never infer or backfill ownership into retained invoices.
            cur.execute("""
                UPDATE buildings
                SET referral_code = replace(gen_random_uuid()::text, '-', '')
                WHERE referral_code IS NULL OR referral_code = ''
            """)

            # Consents table
            cur.execute("""
                CREATE TABLE IF NOT EXISTS consents (
                    id SERIAL PRIMARY KEY,
                    building_id VARCHAR(64) REFERENCES buildings(building_id) ON DELETE CASCADE,
                    share_with_neighbors BOOLEAN DEFAULT FALSE,
                    share_with_utility BOOLEAN DEFAULT FALSE,
                    updates_opt_in BOOLEAN DEFAULT FALSE,
                    consent_version VARCHAR(16),
                    consent_timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE(building_id)
                )
            """)

            contact_request.create_tables(cur)
            contact_case.create_tables(cur)
            verein.create_tables(cur)
            verein_meetups.create_tables(cur)
            verein_finance.create_tables(cur)
            verein_payments.create_tables(cur)
            equipment.create_tables(cur)
            advisories.create_tables(cur)

            cur.execute("""
                CREATE TABLE IF NOT EXISTS coverage_requests (
                    request_id VARCHAR(64) PRIMARY KEY,
                    email VARCHAR(255) NOT NULL,
                    address TEXT,
                    plz VARCHAR(4) NOT NULL,
                    municipality_name VARCHAR(255) NOT NULL,
                    canton VARCHAR(2),
                    bfs_number INTEGER,
                    roles JSONB NOT NULL DEFAULT '[]',
                    has_solar BOOLEAN,
                    verified BOOLEAN NOT NULL DEFAULT FALSE,
                    verified_at TIMESTAMP,
                    verification_token VARCHAR(128) UNIQUE,
                    token_expires_at TIMESTAMP NOT NULL,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)

            cur.execute("""
                CREATE INDEX IF NOT EXISTS idx_coverage_requests_bfs_verified
                ON coverage_requests (bfs_number, verified)
            """)

            # ADD COLUMN also backfills existing rows; the inline constraint
            # is created once, alongside the column, on either schema path.
            cur.execute("""
                ALTER TABLE buildings ADD COLUMN IF NOT EXISTS preferred_locale
                    TEXT NOT NULL DEFAULT 'de_CH'
                    CHECK (preferred_locale IN ('de_CH', 'fr_CH'))
            """)
            cur.execute("""
                ALTER TABLE coverage_requests ADD COLUMN IF NOT EXISTS preferred_locale
                    TEXT NOT NULL DEFAULT 'de_CH'
                    CHECK (preferred_locale IN ('de_CH', 'fr_CH'))
            """)

            # Keep the seven-column projection accepted by v0.1.21 startup.
            # Existing extended views need recreation; dependencies fail closed.
            cur.execute("""
                DO $$ BEGIN
                    IF EXISTS (
                        SELECT 1 FROM pg_attribute
                        WHERE attrelid = to_regclass('verified_interest')
                          AND attname = 'preferred_locale' AND NOT attisdropped
                    ) THEN
                        DROP VIEW verified_interest;
                    END IF;
                END $$
            """)
            cur.execute("""
                CREATE OR REPLACE VIEW verified_interest AS
                SELECT DISTINCT ON (bfs_number, LOWER(email))
                       bfs_number, LOWER(email) AS email, roles, has_solar,
                       created_at, address_problem, source_id
                FROM (
                    SELECT bfs_number, email, roles, has_solar,
                           registered_at AS created_at,
                           FALSE AS address_problem, 1 AS source_priority,
                           building_id AS source_id
                    FROM buildings
                    WHERE verified = TRUE AND bfs_number IS NOT NULL
                    UNION ALL
                    SELECT bfs_number, email, roles, has_solar, created_at,
                           TRUE AS address_problem, 2 AS source_priority,
                           request_id AS source_id
                    FROM coverage_requests
                    WHERE verified = TRUE AND bfs_number IS NOT NULL
                ) interest
                ORDER BY bfs_number, LOWER(email), source_priority,
                         created_at DESC NULLS LAST, source_id
            """)

            cur.execute("""
                CREATE TABLE IF NOT EXISTS tokens (
                    token VARCHAR(128) PRIMARY KEY,
                    building_id VARCHAR(64) REFERENCES buildings(building_id) ON DELETE CASCADE,
                    token_type VARCHAR(20) NOT NULL,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    used_at TIMESTAMP,
                    expires_at TIMESTAMP,
                    verification_revision BIGINT
                )
            """)

            # Migration: bind verification tokens to the building revision they
            # were issued for. Legacy rows keep NULL and fail closed at
            # confirm time; the column is never backfilled.
            cur.execute("""
                ALTER TABLE tokens ADD COLUMN IF NOT EXISTS verification_revision BIGINT
            """)
            cur.execute("""
                ALTER TABLE tokens ADD COLUMN IF NOT EXISTS coverage_request_id
                    VARCHAR(64) REFERENCES coverage_requests(request_id) ON DELETE CASCADE
                    CHECK (coverage_request_id IS NULL OR
                           (building_id IS NULL AND token_type = 'unsubscribe'))
            """)

            # Idempotent migration: invalidate unused legacy verification
            # tokens that carry no revision. Never backfills a revision;
            # unsubscribe tokens are untouched.
            cur.execute("""
                UPDATE tokens SET used_at = CURRENT_TIMESTAMP
                WHERE token_type = 'verification'
                  AND used_at IS NULL
                  AND verification_revision IS NULL
            """)

            cur.execute("""
                CREATE TABLE IF NOT EXISTS dashboard_access_tokens (
                    token_hash CHAR(64) PRIMARY KEY,
                    building_id VARCHAR(64) NOT NULL REFERENCES buildings(building_id) ON DELETE CASCADE,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    expires_at TIMESTAMP NOT NULL,
                    used_at TIMESTAMP,
                    revoked_at TIMESTAMP
                )
            """)

            # Clusters table
            cur.execute("""
                CREATE TABLE IF NOT EXISTS clusters (
                    building_id VARCHAR(64) PRIMARY KEY REFERENCES buildings(building_id) ON DELETE CASCADE,
                    cluster_id INTEGER NOT NULL,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)

            # Cluster info table
            cur.execute("""
                CREATE TABLE IF NOT EXISTS cluster_info (
                    cluster_id INTEGER PRIMARY KEY,
                    autarky_percent DECIMAL(5, 2),
                    num_members INTEGER,
                    polygon JSONB,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)

            cur.execute("""
                CREATE INDEX IF NOT EXISTS idx_dashboard_access_tokens_building_id
                ON dashboard_access_tokens(building_id)
            """)

            cur.execute("""
                CREATE INDEX IF NOT EXISTS idx_dashboard_access_tokens_expires_at
                ON dashboard_access_tokens(expires_at)
            """)

            # Referrals tracking table
            cur.execute("""
                CREATE TABLE IF NOT EXISTS referrals (
                    id SERIAL PRIMARY KEY,
                    referrer_id VARCHAR(64) REFERENCES buildings(building_id) ON DELETE SET NULL,
                    referred_id VARCHAR(64) REFERENCES buildings(building_id) ON DELETE CASCADE,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE(referred_id)
                )
            """)

            # Analytics events table
            cur.execute("""
                CREATE TABLE IF NOT EXISTS analytics_events (
                    id SERIAL PRIMARY KEY,
                    event_type VARCHAR(64) NOT NULL,
                    building_id VARCHAR(64),
                    data JSONB,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)

            # Communities table
            cur.execute("""
                CREATE TABLE IF NOT EXISTS communities (
                    community_id VARCHAR(64) PRIMARY KEY,
                    name VARCHAR(255) NOT NULL,
                    admin_building_id VARCHAR(64) REFERENCES buildings(building_id),
                    distribution_model VARCHAR(20) DEFAULT 'simple',
                    description TEXT,
                    status VARCHAR(32) DEFAULT 'interested',
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    formation_started_at TIMESTAMP,
                    dso_submitted_at TIMESTAMP,
                    dso_approved_at TIMESTAMP,
                    activated_at TIMESTAMP,
                    vnb_start_confirmation JSONB,
                    vnb_adapter_key VARCHAR(128) NOT NULL DEFAULT 'manual-handover',
                    require_dual_control BOOLEAN NOT NULL DEFAULT FALSE
                )
            """)

            cur.execute("""
                ALTER TABLE communities
                    ADD COLUMN IF NOT EXISTS vnb_start_confirmation JSONB,
                    ADD COLUMN IF NOT EXISTS vnb_adapter_key VARCHAR(128) NOT NULL DEFAULT 'manual-handover',
                    ADD COLUMN IF NOT EXISTS require_dual_control BOOLEAN NOT NULL DEFAULT FALSE
            """)

            # Community members table
            cur.execute("""
                CREATE TABLE IF NOT EXISTS community_members (
                    id SERIAL PRIMARY KEY,
                    community_id VARCHAR(64) REFERENCES communities(community_id) ON DELETE CASCADE,
                    building_id VARCHAR(64) REFERENCES buildings(building_id) ON DELETE CASCADE,
                    role VARCHAR(20) DEFAULT 'member',
                    access_roles JSONB NOT NULL DEFAULT '[]',
                    status VARCHAR(20) DEFAULT 'invited',
                    invited_by VARCHAR(64),
                    joined_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    confirmed_at TIMESTAMP,
                    UNIQUE(community_id, building_id)
                )
            """)

            cur.execute("""
                ALTER TABLE community_members
                    ADD COLUMN IF NOT EXISTS access_roles JSONB NOT NULL DEFAULT '[]'
            """)

            cur.execute("""
                CREATE TABLE IF NOT EXISTS community_role_events (
                    id BIGSERIAL PRIMARY KEY,
                    community_id VARCHAR(64) NOT NULL REFERENCES communities(community_id) ON DELETE CASCADE,
                    building_id VARCHAR(64) NOT NULL REFERENCES buildings(building_id) ON DELETE CASCADE,
                    actor_building_id VARCHAR(64) REFERENCES buildings(building_id) ON DELETE SET NULL,
                    previous_roles JSONB NOT NULL,
                    new_roles JSONB NOT NULL,
                    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
            """)
            # Community documents table
            telemetry.create_tables(cur)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS community_documents (
                    community_id VARCHAR(64) PRIMARY KEY REFERENCES communities(community_id) ON DELETE CASCADE,
                    documents JSONB DEFAULT '{}',
                    generated_at TIMESTAMP
                )
            """)

            # Webhooks table for utility integration
            cur.execute("""
                CREATE TABLE IF NOT EXISTS webhooks (
                    id SERIAL PRIMARY KEY,
                    webhook_type VARCHAR(32) NOT NULL,
                    url VARCHAR(512) NOT NULL,
                    secret VARCHAR(255),
                    events JSONB DEFAULT '[]',
                    active BOOLEAN DEFAULT TRUE,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    last_triggered_at TIMESTAMP,
                    failure_count INTEGER DEFAULT 0
                )
            """)

            # White-label configuration table
            cur.execute("""
                CREATE TABLE IF NOT EXISTS white_label_configs (
                    id SERIAL PRIMARY KEY,
                    territory VARCHAR(64) UNIQUE NOT NULL,
                    utility_name VARCHAR(255),
                    logo_url VARCHAR(512),
                    primary_color VARCHAR(7),
                    secondary_color VARCHAR(7),
                    contact_email VARCHAR(255),
                    contact_phone VARCHAR(32),
                    legal_entity VARCHAR(255),
                    dso_contact VARCHAR(255),
                    active BOOLEAN DEFAULT TRUE,
                    config JSONB DEFAULT '{}',
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)

            cur.execute("""
                CREATE TABLE IF NOT EXISTS sdat_e66_sender_changes (
                    id BIGSERIAL PRIMARY KEY,
                    territory VARCHAR(64) NOT NULL REFERENCES white_label_configs(territory) ON DELETE CASCADE,
                    sender_eics TEXT[] NOT NULL,
                    actor TEXT NOT NULL,
                    changed_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp()
                )
            """)
            cur.execute("""
                CREATE INDEX IF NOT EXISTS idx_sdat_e66_sender_changes_latest
                ON sdat_e66_sender_changes(territory, id DESC)
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS sdat_e66_rejections (
                    id BIGSERIAL PRIMARY KEY,
                    territory TEXT,
                    document_id VARCHAR(64),
                    content_sha256 CHAR(64) NOT NULL,
                    status TEXT NOT NULL CHECK (status IN ('config_invalid', 'eic_rejected')),
                    reason TEXT NOT NULL,
                    sender_change_id BIGINT,
                    expected_receiver_eic TEXT,
                    rejected_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp()
                )
            """)
            if not _has_columns(
                cur, "sdat_e66_rejections", "sender_change_id", "expected_receiver_eic"
            ):
                cur.execute("""
                    ALTER TABLE sdat_e66_rejections
                        ADD COLUMN IF NOT EXISTS sender_change_id BIGINT,
                        ADD COLUMN IF NOT EXISTS expected_receiver_eic TEXT
                """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS sdat_ingestion_schedules (
                    territory VARCHAR(64) PRIMARY KEY REFERENCES white_label_configs(territory) ON DELETE CASCADE,
                    enabled BOOLEAN NOT NULL DEFAULT FALSE,
                    timezone VARCHAR(64) NOT NULL DEFAULT 'Europe/Zurich',
                    local_time TIME NOT NULL DEFAULT '02:00',
                    local_dir VARCHAR(512),
                    max_attempts INTEGER NOT NULL DEFAULT 3 CHECK (max_attempts BETWEEN 1 AND 5),
                    retry_seconds INTEGER NOT NULL DEFAULT 30 CHECK (retry_seconds BETWEEN 0 AND 300),
                    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS sdat_ingestion_runs (
                    id BIGSERIAL PRIMARY KEY,
                    territory VARCHAR(64) NOT NULL REFERENCES white_label_configs(territory) ON DELETE CASCADE,
                    started_at TIMESTAMPTZ NOT NULL,
                    finished_at TIMESTAMPTZ NOT NULL,
                    status VARCHAR(16) NOT NULL,
                    attempts INTEGER NOT NULL,
                    downloaded_files INTEGER NOT NULL DEFAULT 0,
                    imported_files INTEGER NOT NULL DEFAULT 0,
                    imported_readings INTEGER NOT NULL DEFAULT 0,
                    error_code VARCHAR(64),
                    report JSONB NOT NULL DEFAULT '{}'
                )
            """)
            cur.execute("""
                CREATE INDEX IF NOT EXISTS idx_sdat_ingestion_runs_latest
                ON sdat_ingestion_runs(territory, started_at DESC)
            """)
            # SDAT-CH Annex 1 replies OpenLEG owes as the receiver. Header
            # identifiers only; never meter data.
            cur.execute("""
                CREATE TABLE IF NOT EXISTS sdat_replies (
                    id BIGSERIAL PRIMARY KEY,
                    territory VARCHAR(64) NOT NULL REFERENCES white_label_configs(territory) ON DELETE CASCADE,
                    kind VARCHAR(16) NOT NULL CHECK (kind IN ('313', '312', 'syntax_error')),
                    reason VARCHAR(8),
                    state VARCHAR(16) NOT NULL DEFAULT 'pending'
                        CHECK (state IN ('pending', 'publishing', 'sent', 'failed', 'manual')),
                    original_document_id TEXT NOT NULL,
                    original_sender_eic TEXT,
                    original_sender_role TEXT,
                    original_receiver_eic TEXT,
                    original_receiver_role TEXT,
                    original_document_type TEXT,
                    original_created_at TIMESTAMPTZ,
                    business_domain TEXT,
                    acceptance_requested BOOLEAN NOT NULL DEFAULT FALSE,
                    received_at TIMESTAMPTZ NOT NULL,
                    due_at TIMESTAMPTZ NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    last_error VARCHAR(64),
                    remote_name TEXT,
                    sent_at TIMESTAMPTZ,
                    last_checked_at TIMESTAMPTZ,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp()
                )
            """)
            # Reply tables created before publishing rows rotated lack this column.
            cur.execute("""
                ALTER TABLE sdat_replies
                    ADD COLUMN IF NOT EXISTS last_checked_at TIMESTAMPTZ
            """)
            cur.execute("""
                CREATE UNIQUE INDEX IF NOT EXISTS uq_sdat_replies_original
                ON sdat_replies(
                    territory, COALESCE(original_sender_eic, ''),
                    original_document_id, kind
                )
            """)
            cur.execute("""
                CREATE INDEX IF NOT EXISTS idx_sdat_replies_unsent
                ON sdat_replies(due_at, id)
                WHERE state IN ('pending', 'publishing', 'failed', 'manual')
            """)

            # Scheduled emails table
            cur.execute("""
                CREATE TABLE IF NOT EXISTS scheduled_emails (
                    id SERIAL PRIMARY KEY,
                    building_id VARCHAR(64) REFERENCES buildings(building_id) ON DELETE CASCADE,
                    email VARCHAR(255) NOT NULL,
                    template_key VARCHAR(64) NOT NULL,
                    send_at TIMESTAMP NOT NULL,
                    sent_at TIMESTAMP,
                    status VARCHAR(20) DEFAULT 'pending',
                    error_message TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)

            # Guarded migration: bounded retry bookkeeping for the queue (#519)
            cur.execute("""
                ALTER TABLE scheduled_emails
                ADD COLUMN IF NOT EXISTS retry_count INTEGER DEFAULT 0
            """)

            cur.execute("""
                ALTER TABLE scheduled_emails
                ADD COLUMN IF NOT EXISTS public_payload JSONB,
                ADD COLUMN IF NOT EXISTS public_source TEXT,
                ADD COLUMN IF NOT EXISTS public_dispatch_claimed BOOLEAN NOT NULL DEFAULT FALSE
            """)
            cur.execute("""
                CREATE INDEX IF NOT EXISTS idx_scheduled_public_email_pending
                ON scheduled_emails (send_at, id)
                WHERE status = 'pending' AND public_payload IS NOT NULL
            """)

            # Street leaderboard cache table
            cur.execute("""
                CREATE TABLE IF NOT EXISTS street_stats (
                    street_name VARCHAR(255) PRIMARY KEY,
                    building_count INTEGER DEFAULT 0,
                    community_count INTEGER DEFAULT 0,
                    total_referrals INTEGER DEFAULT 0,
                    last_updated TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)

            # Municipalities table
            cur.execute("""
                CREATE TABLE IF NOT EXISTS municipalities (
                    id SERIAL PRIMARY KEY,
                    bfs_number INTEGER UNIQUE,
                    name VARCHAR(255) NOT NULL,
                    kanton VARCHAR(2) DEFAULT 'ZH',
                    dso_name VARCHAR(255),
                    population INTEGER,
                    admin_building_id VARCHAR(64) REFERENCES buildings(building_id),
                    onboarding_status VARCHAR(32) DEFAULT 'pending',
                    data_agreement_signed_at TIMESTAMP,
                    subdomain VARCHAR(64) UNIQUE,
                    config JSONB DEFAULT '{}',
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)

            cur.execute("""
                CREATE TABLE IF NOT EXISTS municipality_access_tokens (
                    token_hash CHAR(64) PRIMARY KEY,
                    municipality_id INTEGER NOT NULL REFERENCES municipalities(id) ON DELETE CASCADE,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    expires_at TIMESTAMP NOT NULL,
                    used_at TIMESTAMP,
                    revoked_at TIMESTAMP
                )
            """)

            cur.execute("""
                CREATE INDEX IF NOT EXISTS idx_municipality_access_tokens_municipality_id
                ON municipality_access_tokens(municipality_id)
            """)

            cur.execute("""
                CREATE INDEX IF NOT EXISTS idx_municipality_access_tokens_expires_at
                ON municipality_access_tokens(expires_at)
            """)

            cur.execute("""
                CREATE TABLE IF NOT EXISTS municipality_claims (
                    id BIGSERIAL PRIMARY KEY,
                    municipality_id INTEGER NOT NULL REFERENCES municipalities(id) ON DELETE CASCADE,
                    email VARCHAR(255) NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending'
                        CHECK (status IN ('pending', 'approved', 'rejected')),
                    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    reviewed_by TEXT,
                    reviewed_at TIMESTAMP,
                    CHECK (
                        (status = 'pending' AND reviewed_by IS NULL AND reviewed_at IS NULL)
                        OR (status <> 'pending' AND reviewed_by IS NOT NULL AND reviewed_at IS NOT NULL)
                    )
                )
            """)
            cur.execute("""
                ALTER TABLE municipality_claims ADD COLUMN IF NOT EXISTS email_key TEXT COLLATE "C"
            """)
            cur.execute("DROP INDEX IF EXISTS idx_municipality_claims_pending_email")
            cur.execute("DROP INDEX IF EXISTS idx_municipality_claims_approved_email")
            cur.execute("""
                CREATE UNIQUE INDEX IF NOT EXISTS idx_municipality_claims_approved
                ON municipality_claims (municipality_id) WHERE status = 'approved'
            """)
            cur.execute("""
                SELECT id, email FROM municipality_claims WHERE email_key IS NULL
            """)
            for claim in cur.fetchall():
                key = municipality.municipality_claim_email_key(claim["email"])
                if key is not None:
                    cur.execute(
                        "UPDATE municipality_claims SET email_key = %s WHERE id = %s",
                        (key, claim["id"]),
                    )
            cur.execute("""
                CREATE INDEX IF NOT EXISTS idx_municipality_claims_pending_key
                ON municipality_claims (municipality_id, email_key) WHERE status = 'pending'
            """)
            cur.execute("""
                CREATE INDEX IF NOT EXISTS idx_municipality_claims_approved_key
                ON municipality_claims (email_key) WHERE status = 'approved'
            """)
            # Requeue legacy contacts and retire links issued under the old rules
            # in the same transaction as removing the legacy authority column.
            cur.execute("""
                SELECT 1 FROM information_schema.columns
                WHERE table_schema = current_schema()
                    AND table_name = 'municipalities' AND column_name = 'admin_email'
            """)
            if cur.fetchone():
                cur.execute("""
                    SELECT id, admin_email, COALESCE(updated_at, created_at, CURRENT_TIMESTAMP) AS created_at
                    FROM municipalities WHERE admin_email IS NOT NULL
                """)
                for contact in cur.fetchall():
                    email = contact["admin_email"]
                    mid = contact["id"]
                    if municipality.has_pending_municipality_claim(cur, mid, email):
                        continue
                    # A null key marks a malformed legacy address for rejection.
                    key = municipality.municipality_claim_email_key(email)
                    cur.execute(
                        """
                        INSERT INTO municipality_claims (municipality_id, email, email_key, created_at)
                        VALUES (%s, %s, %s, %s)
                        """,
                        (mid, email, key, contact["created_at"]),
                    )
                cur.execute("""
                    UPDATE municipality_access_tokens SET revoked_at = CURRENT_TIMESTAMP
                    WHERE used_at IS NULL AND revoked_at IS NULL
                """)
                cur.execute("ALTER TABLE municipalities DROP COLUMN admin_email")

            # Meter readings (15-min smart meter data)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS meter_readings (
                    id BIGSERIAL PRIMARY KEY,
                    building_id VARCHAR(64) REFERENCES buildings(building_id) ON DELETE CASCADE,
                    timestamp TIMESTAMP NOT NULL,
                    consumption_kwh DECIMAL(10, 4),
                    production_kwh DECIMAL(10, 4),
                    feed_in_kwh DECIMAL(10, 4),
                    source VARCHAR(32) DEFAULT 'csv',
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE(building_id, timestamp)
                )
            """)

            # Data consent tiers
            cur.execute("""
                CREATE TABLE IF NOT EXISTS data_consents (
                    id SERIAL PRIMARY KEY,
                    building_id VARCHAR(64) REFERENCES buildings(building_id) ON DELETE CASCADE,
                    tier INTEGER DEFAULT 1 CHECK (tier BETWEEN 1 AND 3),
                    share_with_municipality BOOLEAN DEFAULT TRUE,
                    share_anonymized_research BOOLEAN DEFAULT FALSE,
                    share_aggregated_providers BOOLEAN DEFAULT FALSE,
                    consent_version VARCHAR(16),
                    consented_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    revoked_at TIMESTAMP,
                    UNIQUE(building_id)
                )
            """)

            # B2B API clients
            cur.execute("""
                CREATE TABLE IF NOT EXISTS api_clients (
                    id SERIAL PRIMARY KEY,
                    company_name VARCHAR(255) NOT NULL,
                    contact_email VARCHAR(255) NOT NULL,
                    api_key_hash VARCHAR(128) UNIQUE NOT NULL,
                    tier VARCHAR(32) DEFAULT 'starter',
                    rate_limit_per_hour INTEGER DEFAULT 100,
                    allowed_cantons JSONB DEFAULT '["ZH"]',
                    active BOOLEAN DEFAULT TRUE,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)

            # API usage tracking
            cur.execute("""
                CREATE TABLE IF NOT EXISTS api_usage (
                    id BIGSERIAL PRIMARY KEY,
                    client_id INTEGER REFERENCES api_clients(id),
                    endpoint VARCHAR(128) NOT NULL,
                    params JSONB,
                    response_size INTEGER,
                    called_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)

            # ElCom tariffs (public data)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS elcom_tariffs (
                    id SERIAL PRIMARY KEY,
                    bfs_number INTEGER NOT NULL,
                    operator_name VARCHAR(255),
                    year INTEGER NOT NULL,
                    category VARCHAR(16) NOT NULL,
                    total_rp_kwh DECIMAL(10, 4),
                    energy_rp_kwh DECIMAL(10, 4),
                    grid_rp_kwh DECIMAL(10, 4),
                    municipality_fee_rp_kwh DECIMAL(10, 4),
                    kev_rp_kwh DECIMAL(10, 4),
                    fetched_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE(bfs_number, operator_name, year, category)
                )
            """)

            # Municipality profiles (aggregated public data)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS municipality_profiles (
                    id SERIAL PRIMARY KEY,
                    bfs_number INTEGER UNIQUE NOT NULL,
                    name VARCHAR(255) NOT NULL,
                    kanton VARCHAR(2) DEFAULT 'ZH',
                    population INTEGER,
                    solar_potential_pct DECIMAL(6, 2),
                    solar_installed_kwp DECIMAL(12, 2),
                    ev_share_pct DECIMAL(6, 2),
                    renewable_heating_pct DECIMAL(6, 2),
                    electricity_consumption_mwh DECIMAL(12, 2),
                    renewable_production_mwh DECIMAL(12, 2),
                    leg_value_gap_chf DECIMAL(10, 2),
                    energy_transition_score DECIMAL(6, 2),
                    pv_score_pct DECIMAL(6, 2),
                    pv_estimated_potential_kw DECIMAL(14, 2),
                    pv_installed_kw DECIMAL(14, 2),
                    pv_untapped_kw DECIMAL(14, 2),
                    pv_annual_potential_gwh DECIMAL(12, 2),
                    pv_snapshot_year INTEGER,
                    pv_plant_match_rate DECIMAL(6, 2),
                    density_per_km2 DECIMAL(10, 2),
                    area_km2 DECIMAL(10, 2),
                    data_sources JSONB DEFAULT '{}',
                    fetched_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)

            # 10-year PV-Nutzungs-Panel (Quelle: dbm-leg-project, BFE-Anlagen kumuliert)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS municipality_pv_panel (
                    bfs_number INTEGER NOT NULL,
                    year INTEGER NOT NULL,
                    added_kw DECIMAL(14, 2),
                    added_plants INTEGER,
                    cumulative_kw DECIMAL(14, 2),
                    estimated_potential_kw DECIMAL(14, 2),
                    score_pct DECIMAL(8, 4),
                    untapped_kw DECIMAL(14, 2),
                    PRIMARY KEY (bfs_number, year)
                )
            """)

            # Sonnendach municipal solar data
            cur.execute("""
                CREATE TABLE IF NOT EXISTS sonnendach_municipal (
                    id SERIAL PRIMARY KEY,
                    bfs_number INTEGER UNIQUE NOT NULL,
                    total_roof_area_m2 DECIMAL(14, 2),
                    suitable_roof_area_m2 DECIMAL(14, 2),
                    potential_kwh_year DECIMAL(14, 2),
                    potential_kwp DECIMAL(12, 2),
                    utilization_pct DECIMAL(6, 2),
                    fetched_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)

            public_data.create_tables(cur)

            # Utility clients (B2B SaaS customers)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS utility_clients (
                    id SERIAL PRIMARY KEY,
                    client_id VARCHAR(64) UNIQUE NOT NULL,
                    company_name VARCHAR(255) NOT NULL,
                    contact_name VARCHAR(255),
                    contact_email VARCHAR(255) NOT NULL,
                    contact_phone VARCHAR(32),
                    vnb_name VARCHAR(255),
                    population INTEGER,
                    kanton VARCHAR(2),
                    tier VARCHAR(32) DEFAULT 'starter',
                    api_key_hash VARCHAR(128) UNIQUE,
                    status VARCHAR(32) DEFAULT 'pending',
                    magic_link_token VARCHAR(128),
                    magic_link_expires_at TIMESTAMP,
                    branding JSONB DEFAULT '{}',
                    billing_email VARCHAR(255),
                    onboarding_step INTEGER DEFAULT 0,
                    last_login_at TIMESTAMP,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)

            cur.execute(
                "ALTER TABLE utility_clients ADD COLUMN IF NOT EXISTS magic_link_token_hash VARCHAR(64)"
            )
            # Pre-upgrade utility links expire at migration. They never grant a
            # session through the new path callback or its digest column.
            cur.execute(
                "UPDATE utility_clients SET magic_link_token=NULL, magic_link_expires_at=NULL WHERE magic_link_token IS NOT NULL"
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_utility_magic_token_hash ON utility_clients(magic_link_token_hash)"
            )

            # Netzbetreiber metering intake: one credential per utility client
            # and territory, with explicit capabilities. Only a secret digest
            # is stored; the key ID is public and identifies the credential.
            # The append-only event table records 'received' before a delivery
            # is processed, then 'completed' with its status; 'refused' covers
            # attempts that never reach processing (digest NULL if unreadable).
            cur.execute("""
                CREATE TABLE IF NOT EXISTS utility_intake_credentials (
                    id BIGSERIAL PRIMARY KEY,
                    key_id VARCHAR(32) UNIQUE NOT NULL,
                    client_id VARCHAR(64) NOT NULL
                        REFERENCES utility_clients(client_id) ON DELETE CASCADE,
                    territory VARCHAR(64) NOT NULL
                        REFERENCES white_label_configs(territory) ON DELETE CASCADE,
                    capabilities TEXT[] NOT NULL CHECK (
                        cardinality(capabilities) > 0
                        AND array_position(capabilities, NULL) IS NULL
                        AND capabilities <@ ARRAY['metering:e66', 'metering:calculated_values']::TEXT[]
                    ),
                    secret_hash CHAR(64) NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
                    created_by TEXT NOT NULL,
                    rotated_from BIGINT UNIQUE REFERENCES utility_intake_credentials(id),
                    revoked_at TIMESTAMPTZ,
                    revoked_by TEXT,
                    last_used_at TIMESTAMPTZ,
                    CHECK ((revoked_at IS NULL) = (revoked_by IS NULL))
                )
            """)
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_utility_intake_credentials_client ON utility_intake_credentials(client_id, id DESC)"
            )
            cur.execute("""
                CREATE TABLE IF NOT EXISTS utility_intake_events (
                    id BIGSERIAL PRIMARY KEY,
                    credential_id BIGINT NOT NULL
                        REFERENCES utility_intake_credentials(id) ON DELETE CASCADE,
                    key_id VARCHAR(32) NOT NULL,
                    client_id VARCHAR(64) NOT NULL,
                    territory VARCHAR(64) NOT NULL,
                    capability TEXT NOT NULL CHECK (
                        capability IN ('metering:e66', 'metering:calculated_values')
                    ),
                    event VARCHAR(16) NOT NULL CHECK (
                        event IN ('received', 'completed', 'refused')
                    ),
                    outcome_status SMALLINT CHECK (outcome_status BETWEEN 100 AND 599),
                    evidence_sha256 CHAR(64),
                    recorded_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
                    CHECK ((event = 'received') = (outcome_status IS NULL)),
                    CHECK (event = 'refused' OR evidence_sha256 IS NOT NULL)
                )
            """)
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_utility_intake_events_credential ON utility_intake_events(credential_id, id DESC)"
            )

            # Open LEG registry: self-submitted, human-moderated directory of
            # Swiss LEGs, independent of which platform (if any) formed them.
            # See docs/leg-registry.md for the product contract.
            cur.execute("""
                CREATE TABLE IF NOT EXISTS leg_registry (
                    id SERIAL PRIMARY KEY,
                    slug VARCHAR(128) UNIQUE NOT NULL,
                    name VARCHAR(255) NOT NULL,
                    kanton VARCHAR(2),
                    plz VARCHAR(10),
                    ort VARCHAR(255),
                    bfs_number INTEGER,
                    vnb_name VARCHAR(255),
                    member_count_estimate INTEGER,
                    leg_status VARCHAR(32) DEFAULT 'planung',
                    description TEXT,
                    website_url VARCHAR(512),
                    contact_email VARCHAR(255) NOT NULL,
                    moderation_status VARCHAR(32) DEFAULT 'pending',
                    moderation_note TEXT,
                    source VARCHAR(32) DEFAULT 'self_submitted',
                    community_id VARCHAR(64)
                        REFERENCES communities(community_id) ON DELETE SET NULL,
                    claim_token VARCHAR(128),
                    claim_token_expires_at TIMESTAMP,
                    claimed_at TIMESTAMP,
                    claimed_by_email VARCHAR(255),
                    last_verified_at TIMESTAMP,
                    verification_token VARCHAR(128),
                    verification_token_expires_at TIMESTAMP,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)

            cur.execute("""
                ALTER TABLE utility_clients ADD COLUMN IF NOT EXISTS preferred_locale
                    VARCHAR(5) NOT NULL DEFAULT 'de_CH'
                    CHECK (preferred_locale IN ('de_CH', 'fr_CH'))
            """)
            cur.execute("""
                ALTER TABLE leg_registry ADD COLUMN IF NOT EXISTS preferred_locale
                    VARCHAR(5) NOT NULL DEFAULT 'de_CH'
                    CHECK (preferred_locale IN ('de_CH', 'fr_CH'))
            """)
            cur.execute("""
                ALTER TABLE leg_registry ADD COLUMN IF NOT EXISTS without_municipality
                    BOOLEAN NOT NULL DEFAULT FALSE
                    CHECK (NOT without_municipality OR bfs_number IS NULL)
            """)

            # Migration: add verification_token columns to leg_registry if missing
            # (leg_registry shipped in Phase 1 without these Phase 2 columns).
            cur.execute("""
                DO $$
                BEGIN
                    IF NOT EXISTS (
                        SELECT 1 FROM information_schema.columns
                        WHERE table_name = 'leg_registry' AND column_name = 'verification_token'
                    ) THEN
                        ALTER TABLE leg_registry ADD COLUMN verification_token VARCHAR(128);
                        ALTER TABLE leg_registry ADD COLUMN verification_token_expires_at TIMESTAMP;
                    END IF;
                END $$
            """)

            cur.execute("""
                CREATE TABLE IF NOT EXISTS billing_tariffs (
                    id SERIAL PRIMARY KEY,
                    community_id VARCHAR(64) NOT NULL REFERENCES communities(community_id),
                    effective_from TIMESTAMPTZ NOT NULL,
                    effective_to TIMESTAMPTZ,
                    internal_price_chf_per_kwh DECIMAL(12, 6) NOT NULL CHECK (internal_price_chf_per_kwh >= 0),
                    grid_fee_chf_per_kwh DECIMAL(12, 6) NOT NULL CHECK (grid_fee_chf_per_kwh >= 0),
                    settlement_fee_chf_per_kwh DECIMAL(12, 6) NOT NULL DEFAULT 0 CHECK (settlement_fee_chf_per_kwh >= 0),
                    network_level VARCHAR(16) NOT NULL CHECK (network_level IN ('same', 'cross')),
                    distribution_model VARCHAR(20),
                    vat_mode VARCHAR(16),
                    vat_rate_pct DECIMAL(5, 2),
                    payment_days INTEGER,
                    invoice_prefix VARCHAR(32),
                    delivery_method VARCHAR(16),
                    created_at TIMESTAMPTZ DEFAULT NOW(),
                    CONSTRAINT chk_billing_tariffs_distribution_model
                        CHECK (distribution_model IS NULL OR distribution_model IN ('proportional', 'einfach')),
                    CONSTRAINT chk_billing_tariffs_vat_mode
                        CHECK (vat_mode IS NULL OR vat_mode IN ('none', 'standard')),
                    CONSTRAINT chk_billing_tariffs_vat_rate
                        CHECK (
                            CASE
                                WHEN vat_mode IS NULL AND vat_rate_pct IS NULL THEN TRUE
                                WHEN vat_mode = 'none' AND vat_rate_pct = 0 THEN TRUE
                                WHEN vat_mode = 'standard' AND vat_rate_pct > 0 AND vat_rate_pct <= 100 THEN TRUE
                                ELSE FALSE
                            END
                        ),
                    CONSTRAINT chk_billing_tariffs_payment_days
                        CHECK (payment_days IS NULL OR (payment_days BETWEEN 1 AND 365)),
                    CONSTRAINT chk_billing_tariffs_invoice_prefix
                        CHECK (invoice_prefix IS NULL OR invoice_prefix ~ '^[A-Z0-9][A-Z0-9-]{1,15}$'),
                    CONSTRAINT chk_billing_tariffs_delivery_method
                        CHECK (delivery_method IS NULL OR delivery_method IN ('email', 'download')),
                    UNIQUE(community_id, effective_from)
                )
            """)

            # Migration: versioned billing policy columns and their nullable
            # CHECK constraints. Columns stay nullable without defaults so legacy
            # rows are never assigned invented money-path values;
            # get_billing_policy refuses them as incomplete.
            # Exception: the VNB settlement fee defaults to 0. Periods billed
            # before the fee existed were settled without one, so 0 reproduces
            # their stored behaviour instead of inventing a charge.
            # PostgreSQL 16 does not support ADD CONSTRAINT IF NOT EXISTS, so each
            # constraint is added inside a DO block that checks pg_constraint.
            cur.execute("""
                ALTER TABLE billing_tariffs
                    ADD COLUMN IF NOT EXISTS distribution_model VARCHAR(20),
                    ADD COLUMN IF NOT EXISTS vat_mode VARCHAR(16),
                    ADD COLUMN IF NOT EXISTS vat_rate_pct DECIMAL(5, 2),
                    ADD COLUMN IF NOT EXISTS payment_days INTEGER,
                    ADD COLUMN IF NOT EXISTS invoice_prefix VARCHAR(32),
                    ADD COLUMN IF NOT EXISTS delivery_method VARCHAR(16),
                    ADD COLUMN IF NOT EXISTS settlement_fee_chf_per_kwh DECIMAL(12, 6) NOT NULL DEFAULT 0;

                DO $$
                BEGIN
                    IF NOT EXISTS (
                        SELECT 1 FROM pg_constraint
                        WHERE conrelid = 'billing_tariffs'::regclass
                          AND conname = 'chk_billing_tariffs_settlement_fee'
                    ) THEN
                        ALTER TABLE billing_tariffs
                        ADD CONSTRAINT chk_billing_tariffs_settlement_fee
                        CHECK (settlement_fee_chf_per_kwh >= 0);
                    END IF;
                END $$;

                DO $$
                BEGIN
                    IF NOT EXISTS (
                        SELECT 1 FROM pg_constraint
                        WHERE conrelid = 'billing_tariffs'::regclass
                          AND conname = 'chk_billing_tariffs_distribution_model'
                    ) THEN
                        ALTER TABLE billing_tariffs
                        ADD CONSTRAINT chk_billing_tariffs_distribution_model
                        CHECK (distribution_model IS NULL OR distribution_model IN ('proportional', 'einfach'));
                    END IF;
                END $$;

                DO $$
                BEGIN
                    IF NOT EXISTS (
                        SELECT 1 FROM pg_constraint
                        WHERE conrelid = 'billing_tariffs'::regclass
                          AND conname = 'chk_billing_tariffs_vat_mode'
                    ) THEN
                        ALTER TABLE billing_tariffs
                        ADD CONSTRAINT chk_billing_tariffs_vat_mode
                        CHECK (vat_mode IS NULL OR vat_mode IN ('none', 'standard'));
                    END IF;
                END $$;

                DO $$
                BEGIN
                    IF NOT EXISTS (
                        SELECT 1 FROM pg_constraint
                        WHERE conrelid = 'billing_tariffs'::regclass
                          AND conname = 'chk_billing_tariffs_vat_rate'
                    ) THEN
                        ALTER TABLE billing_tariffs
                        ADD CONSTRAINT chk_billing_tariffs_vat_rate
                        CHECK (
                            CASE
                                WHEN vat_mode IS NULL AND vat_rate_pct IS NULL THEN TRUE
                                WHEN vat_mode = 'none' AND vat_rate_pct = 0 THEN TRUE
                                WHEN vat_mode = 'standard' AND vat_rate_pct > 0 AND vat_rate_pct <= 100 THEN TRUE
                                ELSE FALSE
                            END
                        );
                    END IF;
                END $$;

                DO $$
                BEGIN
                    IF NOT EXISTS (
                        SELECT 1 FROM pg_constraint
                        WHERE conrelid = 'billing_tariffs'::regclass
                          AND conname = 'chk_billing_tariffs_payment_days'
                    ) THEN
                        ALTER TABLE billing_tariffs
                        ADD CONSTRAINT chk_billing_tariffs_payment_days
                        CHECK (payment_days IS NULL OR (payment_days BETWEEN 1 AND 365));
                    END IF;
                END $$;

                DO $$
                BEGIN
                    IF NOT EXISTS (
                        SELECT 1 FROM pg_constraint
                        WHERE conrelid = 'billing_tariffs'::regclass
                          AND conname = 'chk_billing_tariffs_invoice_prefix'
                    ) THEN
                        ALTER TABLE billing_tariffs
                        ADD CONSTRAINT chk_billing_tariffs_invoice_prefix
                        CHECK (invoice_prefix IS NULL OR invoice_prefix ~ '^[A-Z0-9][A-Z0-9-]{1,15}$');
                    END IF;
                END $$;

                DO $$
                BEGIN
                    IF NOT EXISTS (
                        SELECT 1 FROM pg_constraint
                        WHERE conrelid = 'billing_tariffs'::regclass
                          AND conname = 'chk_billing_tariffs_delivery_method'
                    ) THEN
                        ALTER TABLE billing_tariffs
                        ADD CONSTRAINT chk_billing_tariffs_delivery_method
                        CHECK (delivery_method IS NULL OR delivery_method IN ('email', 'download'));
                    END IF;
                END $$;
            """)

            cur.execute("""
                CREATE TABLE IF NOT EXISTS billing_periods (
                    id SERIAL PRIMARY KEY,
                    community_id VARCHAR(64) NOT NULL,
                    period_start TIMESTAMPTZ NOT NULL,
                    period_end TIMESTAMPTZ NOT NULL,
                    total_production_kwh DECIMAL(12, 4) DEFAULT 0,
                    total_allocated_kwh DECIMAL(12, 4) DEFAULT 0,
                    total_surplus_kwh DECIMAL(12, 4) DEFAULT 0,
                    total_network_discount_chf DECIMAL(10, 2) DEFAULT 0,
                    distribution_model VARCHAR(32) DEFAULT 'proportional',
                    network_level VARCHAR(16) DEFAULT 'same',
                    internal_price_chf_per_kwh DECIMAL(12, 6),
                    grid_fee_chf_per_kwh DECIMAL(12, 6),
                    battery_snapshot JSONB,
                    timezone VARCHAR(64) NOT NULL DEFAULT 'Europe/Zurich',
                    input_fingerprint VARCHAR(64),
                    source_document_ids JSONB NOT NULL DEFAULT '[]'::jsonb,
                    reconciliation JSONB NOT NULL DEFAULT '{}'::jsonb,
                    billing_policy_snapshot JSONB,
                    prepared_by VARCHAR(64),
                    prepared_at TIMESTAMPTZ,
                    approved_by VARCHAR(64),
                    approved_at TIMESTAMPTZ,
                    calculated_values_fingerprint VARCHAR(64),
                    status VARCHAR(32) DEFAULT 'draft',
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE(community_id, period_start, period_end)
                )
            """)

            cur.execute("""
                CREATE TABLE IF NOT EXISTS billing_line_items (
                    id SERIAL PRIMARY KEY,
                    billing_period_id INTEGER REFERENCES billing_periods(id),
                    participant_id VARCHAR(64) NOT NULL,
                    item_type VARCHAR(32),
                    quantity_kwh DECIMAL(12, 6),
                    unit_price_chf_per_kwh DECIMAL(12, 6),
                    amount_chf DECIMAL(12, 6),
                    consumption_kwh DECIMAL(12, 4) DEFAULT 0,
                    allocated_kwh DECIMAL(12, 4) DEFAULT 0,
                    self_supply_ratio DECIMAL(5, 4) DEFAULT 0,
                    internal_cost_chf DECIMAL(10, 2) DEFAULT 0,
                    network_discount_chf DECIMAL(10, 2) DEFAULT 0,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)

            cur.execute("""
                CREATE INDEX IF NOT EXISTS idx_billing_line_items_period_participant
                ON billing_line_items (billing_period_id, participant_id)
            """)

            cur.execute("""
                ALTER TABLE billing_periods
                    ADD COLUMN IF NOT EXISTS internal_price_chf_per_kwh DECIMAL(12, 6),
                    ADD COLUMN IF NOT EXISTS grid_fee_chf_per_kwh DECIMAL(12, 6),
                    ADD COLUMN IF NOT EXISTS battery_snapshot JSONB,
                    ADD COLUMN IF NOT EXISTS timezone VARCHAR(64) NOT NULL DEFAULT 'Europe/Zurich',
                    ADD COLUMN IF NOT EXISTS input_fingerprint VARCHAR(64),
                    ADD COLUMN IF NOT EXISTS source_document_ids JSONB NOT NULL DEFAULT '[]'::jsonb,
                    ADD COLUMN IF NOT EXISTS reconciliation JSONB NOT NULL DEFAULT '{}'::jsonb,
                    ADD COLUMN IF NOT EXISTS billing_policy_snapshot JSONB,
                    ADD COLUMN IF NOT EXISTS prepared_by VARCHAR(64),
                    ADD COLUMN IF NOT EXISTS prepared_at TIMESTAMPTZ,
                    ADD COLUMN IF NOT EXISTS approved_by VARCHAR(64),
                    ADD COLUMN IF NOT EXISTS approved_at TIMESTAMPTZ,
                    ADD COLUMN IF NOT EXISTS calculated_values_fingerprint VARCHAR(64),
                    ADD COLUMN IF NOT EXISTS status VARCHAR(32) DEFAULT 'draft'
            """)

            cur.execute("""
                CREATE OR REPLACE FUNCTION reject_billing_approval_mutation()
                RETURNS trigger AS $$
                BEGIN
                    RAISE EXCEPTION 'Recorded billing approvals are immutable';
                END;
                $$ LANGUAGE plpgsql
            """)
            cur.execute("""
                DROP TRIGGER IF EXISTS billing_approval_immutable ON billing_periods
            """)
            cur.execute("""
                CREATE TRIGGER billing_approval_immutable
                BEFORE UPDATE OR DELETE ON billing_periods
                FOR EACH ROW WHEN (OLD.approved_at IS NOT NULL)
                EXECUTE FUNCTION reject_billing_approval_mutation()
            """)

            cur.execute("""
                DO $$
                BEGIN
                    IF EXISTS (
                        SELECT 1 FROM information_schema.columns
                        WHERE table_name = 'billing_periods'
                          AND column_name = 'period_start'
                          AND data_type = 'timestamp without time zone'
                    ) THEN
                        ALTER TABLE billing_periods
                            ALTER COLUMN period_start TYPE TIMESTAMPTZ
                                USING period_start AT TIME ZONE 'Europe/Zurich',
                            ALTER COLUMN period_end TYPE TIMESTAMPTZ
                                USING period_end AT TIME ZONE 'Europe/Zurich';
                    END IF;
                END $$
            """)

            cur.execute("""
                ALTER TABLE billing_periods DROP CONSTRAINT IF EXISTS
                    billing_periods_community_id_period_start_period_end_key
            """)
            # The previous app uses IF NOT EXISTS with this legacy name.
            # Keep its name, while retaining the current live-window predicate.
            cur.execute("""
                DO $$ BEGIN
                    IF EXISTS (
                        SELECT 1 FROM pg_index
                        WHERE indexrelid = to_regclass('uq_billing_period_community_window')
                          AND indrelid = 'billing_periods'::regclass
                          AND indpred IS NULL
                    ) THEN
                        DROP INDEX uq_billing_period_community_window;
                    END IF;
                END $$
            """)
            cur.execute("DROP INDEX IF EXISTS idx_billing_period_live_window")
            cur.execute("""
                CREATE UNIQUE INDEX IF NOT EXISTS uq_billing_period_community_window
                ON billing_periods (community_id, period_start, period_end)
                WHERE status IS DISTINCT FROM 'invalidated'
            """)

            cur.execute("""
                ALTER TABLE billing_line_items
                    ADD COLUMN IF NOT EXISTS item_type VARCHAR(32),
                    ADD COLUMN IF NOT EXISTS quantity_kwh DECIMAL(12, 6),
                    ADD COLUMN IF NOT EXISTS unit_price_chf_per_kwh DECIMAL(12, 6),
                    ADD COLUMN IF NOT EXISTS amount_chf DECIMAL(12, 6)
            """)

            cur.execute("""
                CREATE TABLE IF NOT EXISTS invoices (
                    id SERIAL PRIMARY KEY,
                    billing_period_id INTEGER REFERENCES billing_periods(id),
                    community_id VARCHAR(64) NOT NULL,
                    participant_id VARCHAR(64),
                    invoice_number VARCHAR(64),
                    total_chf DECIMAL(10, 2) DEFAULT 0,
                    policy_snapshot JSONB,
                    provenance_snapshot JSONB,
                    line_items_snapshot JSONB,
                    net_chf DECIMAL(10, 2),
                    vat_rate_pct DECIMAL(6, 3),
                    vat_chf DECIMAL(10, 2),
                    gross_chf DECIMAL(10, 2),
                    issue_date DATE,
                    due_date DATE,
                    status VARCHAR(32) DEFAULT 'draft',
                    issued_at TIMESTAMPTZ,
                    paid_at TIMESTAMP,
                    pdf_url TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)

            # Migration: legacy invoices tables predate the immutable per
            # participant snapshots and gain every new column additively.
            cur.execute("""
                ALTER TABLE invoices
                    ADD COLUMN IF NOT EXISTS participant_id VARCHAR(64),
                    ADD COLUMN IF NOT EXISTS policy_snapshot JSONB,
                    ADD COLUMN IF NOT EXISTS provenance_snapshot JSONB,
                    ADD COLUMN IF NOT EXISTS line_items_snapshot JSONB,
                    ADD COLUMN IF NOT EXISTS net_chf DECIMAL(10, 2),
                    ADD COLUMN IF NOT EXISTS vat_rate_pct DECIMAL(6, 3),
                    ADD COLUMN IF NOT EXISTS vat_chf DECIMAL(10, 2),
                    ADD COLUMN IF NOT EXISTS gross_chf DECIMAL(10, 2),
                    ADD COLUMN IF NOT EXISTS issue_date DATE,
                    ADD COLUMN IF NOT EXISTS due_date DATE
            """)

            cur.execute("""
                CREATE UNIQUE INDEX IF NOT EXISTS uq_invoices_period_participant
                ON invoices (billing_period_id, participant_id)
            """)

            # Migration: issued_at is the audit timestamp of a legal document and
            # must be timezone-aware. Legacy naive timestamps are interpreted as
            # UTC, the repository-wide timestamp standard (CONTEXT.md).
            cur.execute("""
                DO $$
                BEGIN
                    IF EXISTS (
                        SELECT 1 FROM information_schema.columns
                        WHERE table_name = 'invoices'
                          AND column_name = 'issued_at'
                          AND data_type = 'timestamp without time zone'
                    ) THEN
                        ALTER TABLE invoices
                            ALTER COLUMN issued_at TYPE TIMESTAMPTZ
                                USING issued_at AT TIME ZONE 'UTC';
                    END IF;
                END $$
            """)

            # Migration: invoice numbers are unique per community, not globally.
            # Two LEGs may share a number; one LEG may never issue it twice.
            cur.execute("""
                ALTER TABLE invoices DROP CONSTRAINT IF EXISTS invoices_invoice_number_key
            """)

            cur.execute("""
                CREATE UNIQUE INDEX IF NOT EXISTS uq_invoices_community_invoice_number
                ON invoices (community_id, invoice_number)
            """)

            # Issued invoices are immutable audit records: no UPDATE, no DELETE.
            # Legacy non-issued rows stay mutable and deletable.
            cur.execute("""
                CREATE OR REPLACE FUNCTION reject_invoice_mutation()
                RETURNS trigger AS $$
                BEGIN
                    IF OLD.status = 'issued' THEN
                        RAISE EXCEPTION 'Issued invoices are immutable';
                    END IF;
                    IF TG_OP = 'DELETE' THEN
                        RETURN OLD;
                    END IF;
                    RETURN NEW;
                END;
                $$ LANGUAGE plpgsql
            """)

            cur.execute("""
                DROP TRIGGER IF EXISTS invoices_immutable ON invoices
            """)

            cur.execute("""
                CREATE TRIGGER invoices_immutable
                BEFORE UPDATE OR DELETE ON invoices
                FOR EACH ROW EXECUTE FUNCTION reject_invoice_mutation()
            """)

            cur.execute("""
                CREATE TABLE IF NOT EXISTS invoice_lifecycle_events (
                    id BIGSERIAL PRIMARY KEY,
                    invoice_id INTEGER NOT NULL REFERENCES invoices(id),
                    community_id VARCHAR(64) NOT NULL,
                    actor_id VARCHAR(64) NOT NULL,
                    event_type VARCHAR(32) NOT NULL,
                    previous_state VARCHAR(32) NOT NULL,
                    new_state VARCHAR(32) NOT NULL,
                    reason TEXT,
                    reference TEXT,
                    effective_date DATE,
                    idempotency_key VARCHAR(128) NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE (invoice_id, idempotency_key),
                    CHECK (previous_state IN ('issued', 'delivered', 'paid', 'cancelled', 'corrected')),
                    CHECK (new_state IN ('issued', 'delivered', 'paid', 'cancelled', 'corrected'))
                )
            """)

            cur.execute("""
                ALTER TABLE invoice_lifecycle_events
                ADD COLUMN IF NOT EXISTS payment_match JSONB
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS invoice_queries (
                    id BIGSERIAL PRIMARY KEY,
                    invoice_id INTEGER NOT NULL REFERENCES invoices(id),
                    community_id VARCHAR(64) NOT NULL,
                    participant_id VARCHAR(64) NOT NULL,
                    category VARCHAR(32) NOT NULL,
                    status VARCHAR(32) NOT NULL DEFAULT 'open',
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS invoice_query_messages (
                    id BIGSERIAL PRIMARY KEY,
                    query_id BIGINT NOT NULL REFERENCES invoice_queries(id) ON DELETE CASCADE,
                    actor_id VARCHAR(64) NOT NULL,
                    message TEXT NOT NULL,
                    attachment_filename TEXT,
                    attachment_data BYTEA,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
            """)
            cur.execute("""
                CREATE INDEX IF NOT EXISTS idx_invoice_queries_invoice
                ON invoice_queries(invoice_id)
            """)
            cur.execute("""
                CREATE INDEX IF NOT EXISTS idx_invoice_queries_community
                ON invoice_queries(community_id)
            """)
            # Quartierakku (#628): one shared storage battery per community
            # with one cost share per participant. One battery per community
            # until a second real-world case shows up.
            cur.execute("""
                CREATE TABLE IF NOT EXISTS community_batteries (
                    community_id VARCHAR(64) PRIMARY KEY REFERENCES communities(community_id) ON DELETE CASCADE,
                    capacity_kwh DECIMAL(10, 2) NOT NULL CHECK (capacity_kwh > 0),
                    annual_cost_chf DECIMAL(12, 2) NOT NULL CHECK (annual_cost_chf >= 0),
                    participant_id VARCHAR(64),
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            cur.execute("""
                ALTER TABLE community_batteries
                ADD COLUMN IF NOT EXISTS participant_id VARCHAR(64)
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS community_battery_shares (
                    community_id VARCHAR(64) NOT NULL REFERENCES communities(community_id) ON DELETE CASCADE,
                    building_id VARCHAR(64) NOT NULL REFERENCES buildings(building_id) ON DELETE CASCADE,
                    share_pct DECIMAL(5, 2) NOT NULL CHECK (share_pct >= 0 AND share_pct <= 100),
                    PRIMARY KEY (community_id, building_id)
                )
            """)
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_community_battery_shares_building "
                "ON community_battery_shares(building_id)"
            )
            cur.execute("""
                CREATE TABLE IF NOT EXISTS invoice_queries (
                    id BIGSERIAL PRIMARY KEY,
                    invoice_id INTEGER NOT NULL REFERENCES invoices(id),
                    community_id VARCHAR(64) NOT NULL,
                    participant_id VARCHAR(64) NOT NULL,
                    category VARCHAR(32) NOT NULL,
                    status VARCHAR(32) NOT NULL DEFAULT 'open',
                    response_due_at TIMESTAMPTZ NOT NULL,
                    reminder_due_at TIMESTAMPTZ NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS invoice_query_messages (
                    id BIGSERIAL PRIMARY KEY,
                    query_id BIGINT NOT NULL REFERENCES invoice_queries(id) ON DELETE CASCADE,
                    actor_id VARCHAR(64) NOT NULL,
                    message TEXT NOT NULL,
                    attachment_filename TEXT,
                    attachment_data BYTEA,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
            """)
            cur.execute("""
                ALTER TABLE invoice_queries
                    ADD COLUMN IF NOT EXISTS response_due_at TIMESTAMPTZ,
                    ADD COLUMN IF NOT EXISTS reminder_due_at TIMESTAMPTZ,
                    ADD COLUMN IF NOT EXISTS reminder_sent_at TIMESTAMPTZ
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS invoice_query_events (
                    id BIGSERIAL PRIMARY KEY,
                    query_id BIGINT NOT NULL REFERENCES invoice_queries(id) ON DELETE CASCADE,
                    actor_id VARCHAR(64) NOT NULL,
                    previous_status VARCHAR(32),
                    new_status VARCHAR(32) NOT NULL,
                    linked_reference VARCHAR(64),
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
            """)
            cur.execute("""
                ALTER TABLE invoice_query_events
                    ADD COLUMN IF NOT EXISTS linked_reference VARCHAR(64)
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS bank_statement_imports (
                    id BIGSERIAL PRIMARY KEY,
                    community_id VARCHAR(64) NOT NULL,
                    actor_id VARCHAR(64) NOT NULL,
                    source_name VARCHAR(255) NOT NULL,
                    message_type VARCHAR(16) NOT NULL,
                    statement_reference TEXT,
                    fingerprint CHAR(64) NOT NULL,
                    imported_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE (community_id, fingerprint),
                    CHECK (message_type IN ('camt.053', 'camt.054'))
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS bank_statement_uploads (
                    id CHAR(32) PRIMARY KEY,
                    statement_import_id BIGINT NOT NULL
                        REFERENCES bank_statement_imports(id) ON DELETE CASCADE,
                    membership_id INTEGER NOT NULL
                        REFERENCES community_members(id) ON DELETE CASCADE,
                    duplicate BOOLEAN NOT NULL
                )
            """)
            cur.execute("""
                CREATE INDEX IF NOT EXISTS ix_bank_statement_uploads_membership
                    ON bank_statement_uploads (membership_id)
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS bank_statement_entries (
                    id BIGSERIAL PRIMARY KEY,
                    statement_import_id BIGINT NOT NULL REFERENCES bank_statement_imports(id),
                    community_id VARCHAR(64) NOT NULL,
                    invoice_id INTEGER REFERENCES invoices(id),
                    entry_reference TEXT NOT NULL,
                    booking_date DATE NOT NULL,
                    amount DECIMAL(14, 2) NOT NULL,
                    currency CHAR(3) NOT NULL,
                    payment_reference TEXT,
                    is_reversal BOOLEAN NOT NULL DEFAULT FALSE,
                    credit_debit_indicator CHAR(4) NOT NULL,
                    match_decision VARCHAR(32) NOT NULL,
                    decided_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    CHECK (match_decision IN (
                        'matched', 'unmatched', 'ambiguous', 'split_payment',
                        'overpayment', 'reversal', 'mismatch'
                    )),
                    CHECK (credit_debit_indicator IN ('CRDT', 'DBIT'))
                )
            """)
            cur.execute("""
                ALTER TABLE bank_statement_entries
                ADD COLUMN IF NOT EXISTS amount_basis TEXT
            """)
            cur.execute("""
                ALTER TABLE bank_statement_entries
                ADD COLUMN IF NOT EXISTS booking_status TEXT,
                ADD COLUMN IF NOT EXISTS debtor_name TEXT,
                ADD COLUMN IF NOT EXISTS remittance_information TEXT,
                ADD COLUMN IF NOT EXISTS bank_references TEXT[],
                ADD COLUMN IF NOT EXISTS legacy_bank_references TEXT[] NOT NULL DEFAULT '{}',
                ADD COLUMN IF NOT EXISTS creditor_references TEXT[] NOT NULL DEFAULT '{}',
                ADD COLUMN IF NOT EXISTS source_statement_reference TEXT,
                ADD COLUMN IF NOT EXISTS servicer_reference TEXT,
                ADD COLUMN IF NOT EXISTS duplicate_reason TEXT,
                ADD COLUMN IF NOT EXISTS bank_account TEXT NOT NULL DEFAULT ''
            """)
            # Migration: one upload can hold statements for several accounts, and
            # each bank numbers its entries per account. Replace the per-import
            # constraint only after its account-scoped successor exists.
            cur.execute("""
                CREATE UNIQUE INDEX IF NOT EXISTS uq_bank_statement_entries_account_reference
                ON bank_statement_entries (statement_import_id, bank_account, entry_reference)
            """)
            cur.execute("""
                ALTER TABLE bank_statement_entries DROP CONSTRAINT IF EXISTS
                    bank_statement_entries_statement_import_id_entry_reference_key
            """)
            # Legacy entry IDs do not distinguish bank values from importer suffixes.
            # With the same amount, currency and direction, an extra reference can
            # hold a credit for review. A missing one can let the same credit book twice.
            cur.execute("""
                UPDATE bank_statement_entries
                SET bank_references = '{}', legacy_bank_references = ARRAY(
                    SELECT DISTINCT reference
                    FROM unnest(ARRAY[
                        entry_reference,
                        regexp_replace(entry_reference, ':[0-9]+$', ''),
                        regexp_replace(entry_reference, ':[0-9]+:[0-9]+$', '')
                    ]) AS candidates(reference)
                    WHERE reference !~* '^[[:space:]]*(NOTPROVIDED)?[[:space:]]*$'
                    ORDER BY reference
                )
                WHERE bank_references IS NULL
            """)
            cur.execute("""
                ALTER TABLE bank_statement_entries
                ALTER COLUMN bank_references SET DEFAULT '{}',
                ALTER COLUMN bank_references SET NOT NULL
            """)
            cur.execute("""
                CREATE INDEX IF NOT EXISTS ix_bank_statement_entries_payment_facts
                ON bank_statement_entries (community_id, amount, currency, credit_debit_indicator)
            """)
            cur.execute("""
                CREATE INDEX IF NOT EXISTS ix_bank_statement_entries_community_id
                ON bank_statement_entries (community_id, id DESC)
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS invoice_delivery_jobs (
                    invoice_id INTEGER PRIMARY KEY REFERENCES invoices(id),
                    community_id VARCHAR(64) NOT NULL,
                    delivery_method VARCHAR(16) NOT NULL,
                    status VARCHAR(16) NOT NULL DEFAULT 'pending',
                    attempt_count INTEGER NOT NULL DEFAULT 1,
                    last_error TEXT,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    CHECK (delivery_method IN ('email', 'download')),
                    CHECK (status IN ('pending', 'sent', 'failed'))
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS invoice_corrections (
                    original_invoice_id INTEGER PRIMARY KEY REFERENCES invoices(id),
                    corrected_invoice_id INTEGER NOT NULL UNIQUE REFERENCES invoices(id),
                    community_id VARCHAR(64) NOT NULL,
                    actor_id VARCHAR(64) NOT NULL,
                    reason TEXT NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    CHECK (original_invoice_id <> corrected_invoice_id)
                )
            """)
            cur.execute("""
                CREATE OR REPLACE FUNCTION reject_invoice_event_mutation()
                RETURNS trigger AS $$
                BEGIN
                    RAISE EXCEPTION 'Invoice lifecycle events are append-only';
                END;
                $$ LANGUAGE plpgsql
            """)
            cur.execute("""
                DROP TRIGGER IF EXISTS invoice_events_append_only
                ON invoice_lifecycle_events
            """)
            cur.execute("""
                CREATE TRIGGER invoice_events_append_only
                BEFORE UPDATE OR DELETE ON invoice_lifecycle_events
                FOR EACH ROW EXECUTE FUNCTION reject_invoice_event_mutation()
            """)

            cur.execute("""
                CREATE TABLE IF NOT EXISTS leg_documents (
                    id SERIAL PRIMARY KEY,
                    community_id VARCHAR(64) NOT NULL,
                    doc_type VARCHAR(64) NOT NULL,
                    filename VARCHAR(255),
                    pdf_data BYTEA,
                    signing_status VARCHAR(32) DEFAULT 'unsigned',
                    deepsign_document_id VARCHAR(128),
                    signed_pdf_url TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)

            cur.execute(
                "ALTER TABLE leg_documents ADD COLUMN IF NOT EXISTS participant_manifest JSONB"
            )

            cur.execute("""
                CREATE TABLE IF NOT EXISTS leg_signature_receipts (
                    community_id VARCHAR(64) NOT NULL REFERENCES communities(community_id) ON DELETE CASCADE,
                    bundle_fingerprint CHAR(64) NOT NULL,
                    building_id VARCHAR(64) NOT NULL REFERENCES buildings(building_id) ON DELETE CASCADE,
                    provider VARCHAR(64) NOT NULL,
                    evidence BYTEA NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (community_id, bundle_fingerprint, building_id)
                )
            """)

            # Migration: align community_id columns with communities.community_id
            # (VARCHAR(64) UUID strings). billing_periods, invoices and
            # leg_documents historically declared INTEGER, making the join to
            # communities impossible. INTEGER -> VARCHAR is a safe widening
            # cast for any pre-existing rows.
            cur.execute("""
                DO $$
                BEGIN
                    IF EXISTS (
                        SELECT 1 FROM information_schema.columns
                        WHERE table_name = 'billing_periods'
                            AND column_name = 'community_id'
                            AND data_type = 'integer'
                    ) THEN
                        ALTER TABLE billing_periods
                            ALTER COLUMN community_id TYPE VARCHAR(64);
                    END IF;
                    IF EXISTS (
                        SELECT 1 FROM information_schema.columns
                        WHERE table_name = 'invoices'
                            AND column_name = 'community_id'
                            AND data_type = 'integer'
                    ) THEN
                        ALTER TABLE invoices
                            ALTER COLUMN community_id TYPE VARCHAR(64);
                    END IF;
                    IF EXISTS (
                        SELECT 1 FROM information_schema.columns
                        WHERE table_name = 'leg_documents'
                            AND column_name = 'community_id'
                            AND data_type = 'integer'
                    ) THEN
                        ALTER TABLE leg_documents
                            ALTER COLUMN community_id TYPE VARCHAR(64);
                    END IF;
                END $$
            """)

            # Migration: add city_id to existing buildings table if missing
            cur.execute("""
                DO $$
                BEGIN
                    IF NOT EXISTS (
                        SELECT 1 FROM information_schema.columns
                        WHERE table_name = 'buildings' AND column_name = 'city_id'
                    ) THEN
                        ALTER TABLE buildings ADD COLUMN city_id VARCHAR(64) DEFAULT 'zurich';
                    END IF;
                END $$;
            """)

            # Create indexes for common queries
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_buildings_email ON buildings(email)"
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_buildings_user_type ON buildings(user_type)"
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_buildings_verified ON buildings(verified)"
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_buildings_referrer ON buildings(referrer_id)"
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_buildings_city_id ON buildings(city_id)"
            )
            # Consent-gated neighbourhood reads (#525): covering indexes for
            # the two resident-visible shapes. The gate predicate itself is
            # untouched; the measurement in
            # docs/consent-gated-reads-measurement.json showed the count at
            # stress scale dropping from ~25 ms to ~7.5 ms and the row set
            # byte-identical, including the no-consent-row case.
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_buildings_city_verified_latlon "
                "ON buildings (city_id, verified, lat, lon)"
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_consents_share "
                "ON consents (building_id) WHERE share_with_neighbors = TRUE"
            )

            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_tokens_building ON tokens(building_id)"
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_tokens_type ON tokens(token_type)"
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_clusters_cluster_id ON clusters(cluster_id)"
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_referrals_referrer ON referrals(referrer_id)"
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_analytics_type ON analytics_events(event_type)"
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_analytics_created ON analytics_events(created_at)"
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_communities_status ON communities(status)"
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_communities_admin ON communities(admin_building_id)"
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_community_members_community ON community_members(community_id)"
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_community_members_building ON community_members(building_id)"
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_community_role_events_community ON community_role_events(community_id, created_at)"
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_webhooks_type ON webhooks(webhook_type)"
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_webhooks_active ON webhooks(active)"
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_scheduled_emails_status ON scheduled_emails(status)"
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_scheduled_emails_send_at ON scheduled_emails(send_at)"
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_scheduled_emails_building ON scheduled_emails(building_id)"
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_municipalities_kanton ON municipalities(kanton)"
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_municipalities_subdomain ON municipalities(subdomain)"
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_meter_readings_building ON meter_readings(building_id)"
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_meter_readings_timestamp ON meter_readings(timestamp)"
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_meter_readings_building_time ON meter_readings(building_id, timestamp)"
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_data_consents_building ON data_consents(building_id)"
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_data_consents_tier ON data_consents(tier)"
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_api_clients_key ON api_clients(api_key_hash)"
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_api_usage_client ON api_usage(client_id)"
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_api_usage_called ON api_usage(called_at)"
            )

            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_elcom_tariffs_bfs ON elcom_tariffs(bfs_number)"
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_elcom_tariffs_year ON elcom_tariffs(year)"
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_municipality_profiles_bfs ON municipality_profiles(bfs_number)"
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_municipality_profiles_kanton ON municipality_profiles(kanton)"
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_sonnendach_municipal_bfs ON sonnendach_municipal(bfs_number)"
            )

            # PV-Nutzungs-Spalten auf bestehende Profile nachziehen
            for column_ddl in (
                "pv_score_pct DECIMAL(6, 2)",
                "pv_estimated_potential_kw DECIMAL(14, 2)",
                "pv_installed_kw DECIMAL(14, 2)",
                "pv_untapped_kw DECIMAL(14, 2)",
                "pv_annual_potential_gwh DECIMAL(12, 2)",
                "pv_snapshot_year INTEGER",
                "pv_plant_match_rate DECIMAL(6, 2)",
                "density_per_km2 DECIMAL(10, 2)",
                "area_km2 DECIMAL(10, 2)",
            ):
                cur.execute(
                    f"ALTER TABLE municipality_profiles ADD COLUMN IF NOT EXISTS {column_ddl}"
                )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_municipality_profiles_pv_score ON municipality_profiles(pv_score_pct DESC)"
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_municipality_pv_panel_year ON municipality_pv_panel(year)"
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_municipality_pv_panel_bfs ON municipality_pv_panel(bfs_number)"
            )

            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_utility_clients_email ON utility_clients(contact_email)"
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_utility_clients_status ON utility_clients(status)"
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_utility_clients_tier ON utility_clients(tier)"
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_utility_clients_kanton ON utility_clients(kanton)"
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_utility_clients_magic_token ON utility_clients(magic_link_token)"
            )

            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_leg_registry_moderation_status ON leg_registry(moderation_status)"
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_leg_registry_kanton ON leg_registry(kanton)"
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_leg_registry_plz ON leg_registry(plz)"
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_leg_registry_claim_token ON leg_registry(claim_token)"
            )

            # Versioned, idempotent VNB formation exchange. Private package and
            # acknowledgement bytes are never selected by ordinary read models.
            cur.execute("""
                CREATE TABLE IF NOT EXISTS vnb_submission_cases (
                    case_id VARCHAR(64) PRIMARY KEY,
                    community_id VARCHAR(64) NOT NULL REFERENCES communities(community_id) ON DELETE CASCADE,
                    created_by VARCHAR(64) NOT NULL,
                    delivered_by VARCHAR(64),
                    adapter_key VARCHAR(128) NOT NULL,
                    contract_version VARCHAR(64) NOT NULL,
                    capability_snapshot JSONB NOT NULL DEFAULT '[]'::jsonb,
                    payload_fingerprint VARCHAR(64) NOT NULL,
                    state VARCHAR(32) NOT NULL,
                    next_action VARCHAR(64) NOT NULL,
                    external_request_id VARCHAR(255),
                    response_status VARCHAR(128),
                    manual_package BYTEA,
                    response_evidence BYTEA,
                    retryable BOOLEAN NOT NULL DEFAULT FALSE,
                    failure_code VARCHAR(128),
                    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    attempted_at TIMESTAMPTZ,
                    delivered_at TIMESTAMPTZ,
                    acknowledged_at TIMESTAMPTZ,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    CHECK (state IN ('claimed', 'prepared', 'delivered', 'acknowledged', 'rejected', 'failed'))
                )
            """)
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_vnb_submission_cases_community ON vnb_submission_cases(community_id, created_at DESC)"
            )
            cur.execute("""
                CREATE UNIQUE INDEX IF NOT EXISTS uq_vnb_submission_active_community
                ON vnb_submission_cases(community_id)
                WHERE state IN ('claimed', 'prepared', 'delivered', 'acknowledged')
            """)
            # A failed attempt stays in the history and a retry claims a new
            # case for the same payload. Every other state keeps one case per
            # payload, as the former table constraint did.
            cur.execute("""
                CREATE UNIQUE INDEX IF NOT EXISTS uq_vnb_submission_payload
                ON vnb_submission_cases(community_id, contract_version, payload_fingerprint)
                WHERE state <> 'failed'
            """)
            cur.execute("""
                ALTER TABLE vnb_submission_cases DROP CONSTRAINT IF EXISTS
                    vnb_submission_cases_community_id_contract_version_payload__key
            """)

            cur.execute("""
                CREATE TABLE IF NOT EXISTS vnb_mutation_cases (
                    case_id VARCHAR(64) PRIMARY KEY,
                    mutation_id VARCHAR(128) NOT NULL,
                    community_id VARCHAR(64) NOT NULL REFERENCES communities(community_id) ON DELETE CASCADE,
                    participant_id VARCHAR(64) NOT NULL,
                    created_by VARCHAR(64) NOT NULL,
                    mutation_type VARCHAR(16) NOT NULL CHECK (mutation_type IN ('join', 'exit', 'change')),
                    effective_date DATE NOT NULL,
                    source_agreement_id VARCHAR(128) NOT NULL,
                    before_facts JSONB NOT NULL,
                    after_facts JSONB NOT NULL,
                    adapter_key VARCHAR(128) NOT NULL,
                    contract_version VARCHAR(64) NOT NULL,
                    capability_snapshot JSONB NOT NULL DEFAULT '[]'::jsonb,
                    payload_fingerprint VARCHAR(64) NOT NULL,
                    state VARCHAR(32) NOT NULL,
                    next_action VARCHAR(64) NOT NULL,
                    external_request_id VARCHAR(255),
                    response_status VARCHAR(128),
                    manual_package BYTEA,
                    retryable BOOLEAN NOT NULL DEFAULT FALSE,
                    failure_code VARCHAR(128),
                    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE (community_id, mutation_id),
                    CHECK (state IN ('claimed', 'prepared', 'delivered', 'acknowledged', 'rejected', 'failed', 'superseded'))
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS vnb_mutation_events (
                    id BIGSERIAL PRIMARY KEY,
                    case_id VARCHAR(64) NOT NULL REFERENCES vnb_mutation_cases(case_id) ON DELETE CASCADE,
                    state VARCHAR(32) NOT NULL,
                    external_request_id VARCHAR(255),
                    response_status VARCHAR(128),
                    evidence BYTEA,
                    retryable BOOLEAN NOT NULL DEFAULT FALSE,
                    failure_code VARCHAR(128),
                    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE NULLS NOT DISTINCT (case_id, state, external_request_id, response_status)
                )
            """)
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_vnb_mutations_community ON vnb_mutation_cases(community_id, created_at DESC)"
            )

            # Private operator API credentials and transactional event outbox.
            cur.execute("""
                CREATE TABLE IF NOT EXISTS operator_api_clients (
                    id VARCHAR(64) PRIMARY KEY,
                    community_id VARCHAR(64) NOT NULL REFERENCES communities(community_id) ON DELETE CASCADE,
                    created_by VARCHAR(64) NOT NULL,
                    name VARCHAR(128) NOT NULL,
                    capabilities JSONB NOT NULL,
                    token_hash VARCHAR(64) UNIQUE NOT NULL,
                    webhook_url TEXT,
                    webhook_secret_version INTEGER NOT NULL DEFAULT 1,
                    rate_limit_per_hour INTEGER NOT NULL DEFAULT 100 CHECK (rate_limit_per_hour > 0),
                    active BOOLEAN NOT NULL DEFAULT TRUE,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    rotated_at TIMESTAMPTZ,
                    revoked_at TIMESTAMPTZ,
                    last_used_at TIMESTAMPTZ
                )
            """)
            cur.execute("""
                ALTER TABLE operator_api_clients
                    ADD COLUMN IF NOT EXISTS webhook_secret_version INTEGER NOT NULL DEFAULT 1
            """)
            cur.execute("""
                ALTER TABLE operator_api_clients
                    ADD COLUMN IF NOT EXISTS webhook_secret TEXT
            """)
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_operator_clients_community ON operator_api_clients(community_id)"
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_operator_clients_token ON operator_api_clients(token_hash) WHERE active=TRUE"
            )
            cur.execute("""
                CREATE TABLE IF NOT EXISTS operator_api_usage (
                    id BIGSERIAL PRIMARY KEY,
                    client_id VARCHAR(64) NOT NULL REFERENCES operator_api_clients(id) ON DELETE CASCADE,
                    endpoint VARCHAR(255) NOT NULL,
                    called_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
            """)
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_operator_usage_limit ON operator_api_usage(client_id,called_at DESC)"
            )
            cur.execute("""
                CREATE TABLE IF NOT EXISTS operator_events (
                    event_id VARCHAR(64) PRIMARY KEY,
                    event_type VARCHAR(128) NOT NULL,
                    schema_version VARCHAR(32) NOT NULL CHECK (schema_version = 'operator-event/1'),
                    aggregate_id VARCHAR(128) NOT NULL,
                    community_id VARCHAR(64) NOT NULL REFERENCES communities(community_id) ON DELETE CASCADE,
                    payload JSONB NOT NULL,
                    occurred_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE(event_type,event_id)
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS operator_webhook_deliveries (
                    delivery_id VARCHAR(64) PRIMARY KEY,
                    event_id VARCHAR(64) NOT NULL REFERENCES operator_events(event_id) ON DELETE CASCADE,
                    client_id VARCHAR(64) NOT NULL REFERENCES operator_api_clients(id) ON DELETE CASCADE,
                    status VARCHAR(16) NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','processing','retry','delivered','failed')),
                    attempt_count INTEGER NOT NULL DEFAULT 0,
                    response_status INTEGER,
                    next_attempt_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    last_attempt_at TIMESTAMPTZ,
                    claimed_at TIMESTAMPTZ,
                    claim_id VARCHAR(64),
                    UNIQUE(event_id,client_id)
                )
            """)
            cur.execute(
                "ALTER TABLE operator_events DROP CONSTRAINT IF EXISTS operator_events_schema_version_check"
            )
            cur.execute(
                "ALTER TABLE operator_events ADD CONSTRAINT operator_events_schema_version_check CHECK (schema_version = 'operator-event/1')"
            )
            cur.execute(
                "ALTER TABLE operator_webhook_deliveries ADD COLUMN IF NOT EXISTS claimed_at TIMESTAMPTZ"
            )
            cur.execute(
                "ALTER TABLE operator_webhook_deliveries ADD COLUMN IF NOT EXISTS claim_id VARCHAR(64)"
            )
            cur.execute(
                "ALTER TABLE operator_webhook_deliveries DROP CONSTRAINT IF EXISTS operator_webhook_deliveries_status_check"
            )
            cur.execute(
                "ALTER TABLE operator_webhook_deliveries ADD CONSTRAINT operator_webhook_deliveries_status_check CHECK (status IN ('pending','processing','retry','delivered','failed'))"
            )

            # Community correspondence ledger: shared in/out mail log per LEG
            # (email and physical post, manually logged). Phase 6 MVP, see
            # docs/leg-registry.md.
            cur.execute("""
                CREATE TABLE IF NOT EXISTS correspondence_log (
                    id SERIAL PRIMARY KEY,
                    community_id VARCHAR(64) NOT NULL,
                    direction VARCHAR(8) NOT NULL,
                    channel VARCHAR(16) NOT NULL,
                    counterparty VARCHAR(255),
                    subject VARCHAR(255),
                    notes TEXT,
                    logged_by VARCHAR(64),
                    attachment_filename VARCHAR(255),
                    attachment_mime VARCHAR(64),
                    attachment_data BYTEA,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            cur.execute(
                "ALTER TABLE correspondence_log ADD COLUMN IF NOT EXISTS attachment_filename VARCHAR(255)"
            )
            cur.execute(
                "ALTER TABLE correspondence_log ADD COLUMN IF NOT EXISTS attachment_mime VARCHAR(64)"
            )
            cur.execute(
                "ALTER TABLE correspondence_log ADD COLUMN IF NOT EXISTS attachment_data BYTEA"
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_correspondence_log_community ON correspondence_log(community_id)"
            )

            # LEA autonomous reports (instance ops, posted via /api/internal/*)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS lea_reports (
                    id SERIAL PRIMARY KEY,
                    job_name VARCHAR(128) NOT NULL,
                    created_at TIMESTAMPTZ DEFAULT NOW(),
                    summary_text TEXT,
                    status VARCHAR(32) DEFAULT 'ok'
                )
            """)
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_lea_reports_job ON lea_reports(job_name)"
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_lea_reports_created ON lea_reports(created_at DESC)"
            )
            cur.execute("""
                CREATE TABLE IF NOT EXISTS ops_snapshots (
                    id SERIAL PRIMARY KEY,
                    source VARCHAR(64) NOT NULL,
                    category VARCHAR(64) NOT NULL,
                    status VARCHAR(32) DEFAULT 'ok',
                    summary_text TEXT,
                    payload JSONB DEFAULT '{}'::jsonb,
                    created_at TIMESTAMPTZ DEFAULT NOW()
                )
            """)
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_ops_snapshots_source ON ops_snapshots(source)"
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_ops_snapshots_category ON ops_snapshots(category)"
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_ops_snapshots_created ON ops_snapshots(created_at DESC)"
            )

            # Versioned, idempotent VNB formation exchange. Private package and
            # acknowledgement bytes are never selected by ordinary read models.
            cur.execute("""
                CREATE TABLE IF NOT EXISTS vnb_submission_cases (
                    case_id VARCHAR(64) PRIMARY KEY,
                    community_id VARCHAR(64) NOT NULL REFERENCES communities(community_id) ON DELETE CASCADE,
                    created_by VARCHAR(64) NOT NULL,
                    delivered_by VARCHAR(64),
                    adapter_key VARCHAR(128) NOT NULL,
                    contract_version VARCHAR(64) NOT NULL,
                    capability_snapshot JSONB NOT NULL DEFAULT '[]'::jsonb,
                    payload_fingerprint VARCHAR(64) NOT NULL,
                    state VARCHAR(32) NOT NULL,
                    next_action VARCHAR(64) NOT NULL,
                    external_request_id VARCHAR(255),
                    response_status VARCHAR(128),
                    manual_package BYTEA,
                    response_evidence BYTEA,
                    retryable BOOLEAN NOT NULL DEFAULT FALSE,
                    failure_code VARCHAR(128),
                    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    attempted_at TIMESTAMPTZ,
                    delivered_at TIMESTAMPTZ,
                    acknowledged_at TIMESTAMPTZ,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    CHECK (state IN ('claimed', 'prepared', 'delivered', 'acknowledged', 'rejected', 'failed'))
                )
            """)
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_vnb_submission_cases_community ON vnb_submission_cases(community_id, created_at DESC)"
            )
            cur.execute("""
                CREATE UNIQUE INDEX IF NOT EXISTS uq_vnb_submission_active_community
                ON vnb_submission_cases(community_id)
                WHERE state IN ('claimed', 'prepared', 'delivered', 'acknowledged')
            """)

            cur.execute("""
                CREATE TABLE IF NOT EXISTS vnb_mutation_cases (
                    case_id VARCHAR(64) PRIMARY KEY,
                    mutation_id VARCHAR(128) NOT NULL,
                    community_id VARCHAR(64) NOT NULL REFERENCES communities(community_id) ON DELETE CASCADE,
                    participant_id VARCHAR(64) NOT NULL,
                    created_by VARCHAR(64) NOT NULL,
                    mutation_type VARCHAR(16) NOT NULL CHECK (mutation_type IN ('join', 'exit', 'change')),
                    effective_date DATE NOT NULL,
                    source_agreement_id VARCHAR(128) NOT NULL,
                    before_facts JSONB NOT NULL,
                    after_facts JSONB NOT NULL,
                    adapter_key VARCHAR(128) NOT NULL,
                    contract_version VARCHAR(64) NOT NULL,
                    capability_snapshot JSONB NOT NULL DEFAULT '[]'::jsonb,
                    payload_fingerprint VARCHAR(64) NOT NULL,
                    state VARCHAR(32) NOT NULL,
                    next_action VARCHAR(64) NOT NULL,
                    external_request_id VARCHAR(255),
                    response_status VARCHAR(128),
                    manual_package BYTEA,
                    retryable BOOLEAN NOT NULL DEFAULT FALSE,
                    failure_code VARCHAR(128),
                    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE (community_id, mutation_id),
                    CHECK (state IN ('claimed', 'prepared', 'delivered', 'acknowledged', 'rejected', 'failed', 'superseded'))
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS vnb_mutation_events (
                    id BIGSERIAL PRIMARY KEY,
                    case_id VARCHAR(64) NOT NULL REFERENCES vnb_mutation_cases(case_id) ON DELETE CASCADE,
                    state VARCHAR(32) NOT NULL,
                    external_request_id VARCHAR(255),
                    response_status VARCHAR(128),
                    evidence BYTEA,
                    retryable BOOLEAN NOT NULL DEFAULT FALSE,
                    failure_code VARCHAR(128),
                    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE NULLS NOT DISTINCT (case_id, state, external_request_id, response_status)
                )
            """)
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_vnb_mutations_community ON vnb_mutation_cases(community_id, created_at DESC)"
            )

            cur.execute("""
                CREATE TABLE IF NOT EXISTS operator_api_clients (
                    id VARCHAR(64) PRIMARY KEY,
                    community_id VARCHAR(64) NOT NULL REFERENCES communities(community_id) ON DELETE CASCADE,
                    created_by VARCHAR(64) NOT NULL,
                    name VARCHAR(128) NOT NULL,
                    capabilities JSONB NOT NULL,
                    token_hash VARCHAR(64) UNIQUE NOT NULL,
                    webhook_url TEXT,
                    rate_limit_per_hour INTEGER NOT NULL DEFAULT 100 CHECK (rate_limit_per_hour > 0),
                    active BOOLEAN NOT NULL DEFAULT TRUE,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    rotated_at TIMESTAMPTZ,
                    revoked_at TIMESTAMPTZ,
                    last_used_at TIMESTAMPTZ
                )
            """)
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_operator_clients_community ON operator_api_clients(community_id)"
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_operator_clients_token ON operator_api_clients(token_hash) WHERE active=TRUE"
            )
            cur.execute("""
                CREATE TABLE IF NOT EXISTS operator_api_usage (
                    id BIGSERIAL PRIMARY KEY,
                    client_id VARCHAR(64) NOT NULL REFERENCES operator_api_clients(id) ON DELETE CASCADE,
                    endpoint VARCHAR(255) NOT NULL,
                    called_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
            """)
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_operator_usage_limit ON operator_api_usage(client_id,called_at DESC)"
            )
            cur.execute("""
                CREATE TABLE IF NOT EXISTS operator_action_idempotency (
                    community_id VARCHAR(64) NOT NULL REFERENCES communities(community_id) ON DELETE CASCADE,
                    action VARCHAR(128) NOT NULL,
                    idempotency_key VARCHAR(128) NOT NULL,
                    request_hash VARCHAR(64) NOT NULL,
                    response JSONB,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (community_id, action, idempotency_key)
                )
            """)
            cur.execute("""
                ALTER TABLE operator_action_idempotency
                ADD COLUMN IF NOT EXISTS completed_at TIMESTAMPTZ
            """)
            # A case can emit multiple updates. Stable event IDs deduplicate a
            # replay; aggregate IDs must not collapse distinct transitions.
            cur.execute("""
                ALTER TABLE operator_events
                DROP CONSTRAINT IF EXISTS operator_events_event_type_aggregate_id_key
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS operator_webhook_deliveries (
                    delivery_id VARCHAR(64) PRIMARY KEY,
                    event_id VARCHAR(64) NOT NULL REFERENCES operator_events(event_id) ON DELETE CASCADE,
                    client_id VARCHAR(64) NOT NULL REFERENCES operator_api_clients(id) ON DELETE CASCADE,
                    status VARCHAR(16) NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','processing','retry','delivered','failed')),
                    attempt_count INTEGER NOT NULL DEFAULT 0,
                    response_status INTEGER,
                    next_attempt_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    last_attempt_at TIMESTAMPTZ,
                    claimed_at TIMESTAMPTZ,
                    claim_id VARCHAR(64),
                    UNIQUE(event_id,client_id)
                )
            """)
            cur.execute(
                "ALTER TABLE operator_webhook_deliveries ADD COLUMN IF NOT EXISTS claimed_at TIMESTAMPTZ"
            )
            cur.execute(
                "ALTER TABLE operator_webhook_deliveries ADD COLUMN IF NOT EXISTS claim_id VARCHAR(64)"
            )

            cur.execute("""
                CREATE TABLE IF NOT EXISTS metering_points (
                    metering_point_id VARCHAR(64) PRIMARY KEY,
                    vnb_community_id VARCHAR(64),
                    community_id VARCHAR(64) REFERENCES communities(community_id)
                        ON DELETE SET NULL,
                    building_id VARCHAR(64) REFERENCES buildings(building_id)
                        ON DELETE SET NULL,
                    alias VARCHAR(128),
                    address TEXT,
                    active BOOLEAN DEFAULT TRUE,
                    expected_directions VARCHAR(16)[] CHECK (
                        expected_directions IS NULL OR (
                            cardinality(expected_directions) > 0
                            AND expected_directions <@ ARRAY['consumption', 'production']::VARCHAR(16)[]
                        )
                    ),
                    first_seen_at TIMESTAMPTZ DEFAULT NOW(),
                    updated_at TIMESTAMPTZ DEFAULT NOW()
                )
            """)
            if not _has_columns(
                cur,
                "metering_points",
                "assignment_effective_from",
                "assignment_effective_until",
                "assignment_reference",
                "assignment_actor",
                "assignment_recorded_at",
            ):
                cur.execute("""
                    ALTER TABLE metering_points
                        ADD COLUMN IF NOT EXISTS assignment_effective_from TIMESTAMPTZ,
                        ADD COLUMN IF NOT EXISTS assignment_effective_until TIMESTAMPTZ,
                        ADD COLUMN IF NOT EXISTS assignment_reference VARCHAR(128),
                        ADD COLUMN IF NOT EXISTS assignment_actor VARCHAR(64),
                        ADD COLUMN IF NOT EXISTS assignment_recorded_at TIMESTAMPTZ
                """)
            cur.execute("""
                DO $$ BEGIN
                    IF NOT EXISTS (
                        SELECT 1 FROM pg_constraint
                        WHERE conname = 'chk_metering_assignment_validity'
                          AND conrelid = 'metering_points'::regclass
                    ) THEN
                        ALTER TABLE metering_points ADD CONSTRAINT
                            chk_metering_assignment_validity CHECK (
                                (assignment_effective_from IS NULL
                                 AND assignment_effective_until IS NULL
                                 AND assignment_reference IS NULL
                                 AND assignment_actor IS NULL
                                 AND assignment_recorded_at IS NULL)
                                OR
                                (assignment_effective_from IS NOT NULL
                                 AND assignment_reference IS NOT NULL
                                 AND btrim(assignment_reference) <> ''
                                 AND assignment_actor IS NOT NULL
                                 AND assignment_actor = 'admin-token'
                                 AND assignment_recorded_at IS NOT NULL
                                 AND (assignment_effective_until IS NULL
                                      OR assignment_effective_until > assignment_effective_from))
                            );
                    END IF;
                END $$
            """)
            # Migration: add expected_directions to existing metering_points
            # tables. Legacy rows stay NULL: the migration must not invent a
            # direction for existing citizen data.
            if not _has_columns(cur, "metering_points", "expected_directions"):
                cur.execute("""
                    ALTER TABLE metering_points
                        ADD COLUMN expected_directions VARCHAR(16)[] CHECK (
                            expected_directions IS NULL OR (
                                cardinality(expected_directions) > 0
                                AND expected_directions <@ ARRAY['consumption', 'production']::VARCHAR(16)[]
                            )
                        )
                """)
            cur.execute("""
                DO $migration$ BEGIN
                    IF NOT EXISTS (
                        SELECT 1 FROM pg_trigger
                        WHERE tgrelid = 'metering_points'::regclass
                          AND tgname = 'metering_assignment_binding_changed'
                    ) THEN
                        CREATE OR REPLACE FUNCTION clear_metering_assignment_validity()
                        RETURNS TRIGGER AS $trigger$
                        BEGIN
                            NEW.assignment_effective_from := NULL;
                            NEW.assignment_effective_until := NULL;
                            NEW.assignment_reference := NULL;
                            NEW.assignment_actor := NULL;
                            NEW.assignment_recorded_at := NULL;
                            RETURN NEW;
                        END;
                        $trigger$ LANGUAGE plpgsql;

                        CREATE TRIGGER metering_assignment_binding_changed
                        BEFORE UPDATE OF vnb_community_id, community_id, building_id,
                            expected_directions ON metering_points
                        FOR EACH ROW
                        WHEN ((OLD.vnb_community_id, OLD.community_id, OLD.building_id,
                               OLD.expected_directions) IS DISTINCT FROM
                              (NEW.vnb_community_id, NEW.community_id, NEW.building_id,
                               NEW.expected_directions))
                        EXECUTE FUNCTION clear_metering_assignment_validity();
                    END IF;
                    IF to_regclass('idx_metering_points_building') IS NULL THEN
                        CREATE INDEX IF NOT EXISTS idx_metering_points_building ON metering_points(building_id);
                    END IF;
                    IF to_regclass('idx_metering_points_community') IS NULL THEN
                        CREATE INDEX IF NOT EXISTS idx_metering_points_community ON metering_points(community_id);
                    END IF;
                    IF to_regclass('idx_metering_points_vnb_community') IS NULL THEN
                        CREATE INDEX IF NOT EXISTS idx_metering_points_vnb_community ON metering_points(vnb_community_id);
                    END IF;
                END $migration$
            """)

            cur.execute("""
                CREATE TABLE IF NOT EXISTS metering_point_readings (
                    id BIGSERIAL PRIMARY KEY,
                    metering_point_id VARCHAR(64) NOT NULL
                        REFERENCES metering_points(metering_point_id)
                        ON DELETE CASCADE,
                    direction VARCHAR(16) NOT NULL
                        CHECK (direction IN ('consumption', 'production')),
                    measured_at TIMESTAMPTZ NOT NULL,
                    resolution_minutes SMALLINT NOT NULL DEFAULT 15,
                    total_kwh NUMERIC(12, 4),
                    grid_kwh NUMERIC(12, 4),
                    community_kwh NUMERIC(12, 4),
                    condition_code VARCHAR(8),
                    source_document_id VARCHAR(64),
                    source_territory VARCHAR(64),
                    restored_community_id VARCHAR(64),
                    operator_territory VARCHAR(64),
                    imported_at TIMESTAMPTZ DEFAULT statement_timestamp(),
                    CONSTRAINT mpr_interval_source_key UNIQUE NULLS NOT DISTINCT
                        (metering_point_id, direction, measured_at, source_territory)
                )
            """)
            cur.execute("""
                DO $$ BEGIN
                    IF to_regclass('idx_mpr_measured_at') IS NULL THEN
                        CREATE INDEX IF NOT EXISTS idx_mpr_measured_at
                        ON metering_point_readings(measured_at);
                    END IF;
                    IF to_regclass('idx_mpr_document') IS NULL THEN
                        CREATE INDEX IF NOT EXISTS idx_mpr_document
                        ON metering_point_readings(source_document_id);
                    END IF;
                END $$;
            """)

            cur.execute("""
                CREATE TABLE IF NOT EXISTS sdat_imports (
                    id SERIAL PRIMARY KEY,
                    document_id VARCHAR(64) NOT NULL UNIQUE,
                    doc_type VARCHAR(8),
                    file_name VARCHAR(255),
                    vnb_community_id VARCHAR(64),
                    document_created_at TIMESTAMPTZ,
                    period_start TIMESTAMPTZ,
                    period_end TIMESTAMPTZ,
                    block_count INTEGER DEFAULT 0,
                    row_count INTEGER DEFAULT 0,
                    new_count INTEGER DEFAULT 0,
                    corrected_count INTEGER DEFAULT 0,
                    imported_at TIMESTAMPTZ DEFAULT NOW()
                )
            """)
            cur.execute("""
                DO $$ BEGIN
                    IF to_regclass('idx_sdat_imports_period') IS NULL THEN
                        CREATE INDEX IF NOT EXISTS idx_sdat_imports_period ON sdat_imports(period_start);
                    END IF;
                END $$;
            """)
            if not _has_columns(
                cur,
                "sdat_imports",
                "sender_id",
                "receiver_id",
                "admitted_territory",
                "admitted_content_sha256",
                "party_eics_verified",
            ):
                cur.execute("""
                    ALTER TABLE sdat_imports
                        ADD COLUMN IF NOT EXISTS sender_id TEXT,
                        ADD COLUMN IF NOT EXISTS receiver_id TEXT,
                        ADD COLUMN IF NOT EXISTS admitted_territory TEXT,
                        ADD COLUMN IF NOT EXISTS admitted_content_sha256 TEXT,
                        ADD COLUMN IF NOT EXISTS party_eics_verified BOOLEAN NOT NULL DEFAULT FALSE
                """)

            # Match the administrator's recorded BFS number to a configured
            # territory through the municipality register.
            cur.execute("""
                UPDATE buildings admin
                SET city_id = tenant.territory
                FROM municipalities municipality
                JOIN white_label_configs tenant ON tenant.territory = municipality.subdomain
                WHERE admin.city_id IS NULL
                  AND admin.bfs_number = municipality.bfs_number
                  AND EXISTS (
                      SELECT 1 FROM communities leg
                      WHERE leg.admin_building_id = admin.building_id
                  )
            """)

            cur.execute("""
                CREATE TABLE IF NOT EXISTS vnb_calculated_values_deliveries (
                    id BIGSERIAL PRIMARY KEY,
                    contract_version VARCHAR(64) NOT NULL,
                    format_version VARCHAR(32) NOT NULL,
                    transport VARCHAR(16) NOT NULL,
                    territory VARCHAR(64) NOT NULL,
                    community_id VARCHAR(64),
                    period_start TIMESTAMPTZ,
                    period_end TIMESTAMPTZ,
                    timezone VARCHAR(64),
                    source TEXT,
                    vnb_case_id VARCHAR(128),
                    content_fingerprint CHAR(64) NOT NULL,
                    evidence_sha256 CHAR(64) NOT NULL,
                    evidence_bytes BYTEA NOT NULL,
                    status VARCHAR(24) NOT NULL CHECK (
                        status IN ('accepted', 'rejected', 'partially_invalid')
                    ),
                    diagnostics JSONB NOT NULL DEFAULT '[]',
                    normalized_records JSONB NOT NULL DEFAULT '[]',
                    record_count INTEGER NOT NULL DEFAULT 0,
                    received_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    UNIQUE (territory, content_fingerprint)
                )
            """)
            cur.execute("""
                CREATE INDEX IF NOT EXISTS idx_vnb_calculated_values_period
                ON vnb_calculated_values_deliveries
                    (community_id, period_start, period_end, received_at DESC)
            """)
            cur.execute("""
                ALTER TABLE vnb_calculated_values_deliveries
                ADD COLUMN IF NOT EXISTS source_metadata JSONB
            """)
            cur.execute("""
                CREATE INDEX IF NOT EXISTS idx_vnb_e66_evidence_hash
                ON vnb_calculated_values_deliveries (territory, evidence_sha256)
                WHERE format_version = 'e66/1'
            """)
            cur.execute("""
                DO $$ BEGIN
                    IF to_regclass('idx_vnb_e66_accepted_document') IS NULL THEN
                        CREATE INDEX idx_vnb_e66_accepted_document
                        ON vnb_calculated_values_deliveries (vnb_case_id, territory)
                        WHERE format_version = 'e66/1' AND status = 'accepted';
                    END IF;
                END $$;
            """)

            # Withdrawals preserve the original VNB delivery and its evidence.
            cur.execute("""
                CREATE TABLE IF NOT EXISTS vnb_calculated_values_events (
                    id BIGSERIAL PRIMARY KEY,
                    territory VARCHAR(64) NOT NULL,
                    community_id VARCHAR(64) NOT NULL,
                    delivery_id BIGINT NOT NULL REFERENCES vnb_calculated_values_deliveries(id),
                    action VARCHAR(16) NOT NULL CHECK (action = 'withdrawn'),
                    idempotency_key VARCHAR(128) NOT NULL,
                    request_fingerprint CHAR(64) NOT NULL,
                    authenticated_actor VARCHAR(64) NOT NULL,
                    reason TEXT NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    UNIQUE (territory, idempotency_key),
                    UNIQUE (delivery_id)
                )
            """)

            cur.execute("""
                CREATE OR REPLACE FUNCTION reject_calculated_values_event_mutation()
                RETURNS trigger AS $$
                BEGIN
                    RAISE EXCEPTION 'Calculated-values lifecycle events are append-only';
                END;
                $$ LANGUAGE plpgsql
            """)
            cur.execute(
                "DROP TRIGGER IF EXISTS calculated_values_events_append_only "
                "ON vnb_calculated_values_events"
            )
            cur.execute("""
                CREATE TRIGGER calculated_values_events_append_only
                BEFORE UPDATE OR DELETE OR TRUNCATE ON vnb_calculated_values_events
                FOR EACH STATEMENT EXECUTE FUNCTION reject_calculated_values_event_mutation()
            """)

            # Veracity-Flags (#517): Markierungen zu importierten, aber
            # unplausibel erscheinenden Fenstern. Ein Flag sperrt nichts und
            # korrigiert nichts; es macht Befunde vor der Freigabe sichtbar.
            cur.execute("""
                CREATE TABLE IF NOT EXISTS sdat_veracity_flags (
                    id SERIAL PRIMARY KEY,
                    document_id VARCHAR(64) NOT NULL,
                    metering_point_id VARCHAR(64) NOT NULL,
                    direction VARCHAR(16) NOT NULL,
                    window_start TIMESTAMPTZ,
                    window_end TIMESTAMPTZ,
                    kind VARCHAR(32) NOT NULL,
                    detail TEXT,
                    created_at TIMESTAMPTZ DEFAULT NOW()
                )
            """)
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_sdat_veracity_flags_window "
                "ON sdat_veracity_flags(window_start)"
            )

            # Pre-registration-proof drafts cannot be safely approved or
            # rebound. Retain their evidence and amounts, but release the live
            # window so the operator can prepare a new draft from valid sources.
            # Never invalidate issued periods or any period carrying invoices.
            cur.execute("""
                UPDATE billing_periods p SET status = 'invalidated'
                WHERE p.status = 'draft'
                  AND jsonb_typeof(p.reconciliation->'participant_registrations')
                      IS DISTINCT FROM 'object'
                  AND NOT EXISTS (
                      SELECT 1 FROM invoices i WHERE i.billing_period_id = p.id
                  )
            """)

            for table, column in (
                ("tokens", "token"),
                ("coverage_requests", "verification_token"),
                ("leg_registry", "verification_token"),
                ("leg_registry", "claim_token"),
            ):
                cur.execute(f"""
                    UPDATE {table}
                    SET {column} = 'sha256$' || encode(sha256(convert_to({column}, 'UTF8')), 'hex')
                    WHERE {column} IS NOT NULL AND {column} NOT LIKE 'sha256$%'
                """)
            if extended_locales_enabled():
                # Expand only. A later feature-flag change must never remove an
                # already-persisted recipient language or rewrite preferences.
                for table in (
                    "buildings",
                    "coverage_requests",
                    "utility_clients",
                    "leg_registry",
                ):
                    cur.execute(
                        "SELECT pg_get_constraintdef(oid) AS definition FROM pg_constraint "
                        "WHERE conrelid=%s::regclass AND conname=%s",
                        (table, f"{table}_preferred_locale_check"),
                    )
                    constraint = cur.fetchone()
                    if constraint and all(
                        f"'{locale}'" in constraint["definition"]
                        for locale in ("de_CH", "en", "fr_CH", "it_CH")
                    ):
                        continue
                    cur.execute(
                        f"ALTER TABLE {table} DROP CONSTRAINT IF EXISTS {table}_preferred_locale_check"
                    )
                    cur.execute(
                        f"ALTER TABLE {table} ADD CONSTRAINT {table}_preferred_locale_check CHECK (preferred_locale IN ('de_CH','en','fr_CH','it_CH'))"
                    )

            cur.execute("""
                ALTER TABLE operator_api_clients
                ADD COLUMN IF NOT EXISTS actor_kind TEXT NOT NULL DEFAULT 'service'
                    CHECK (actor_kind IN ('human', 'service', 'agent')),
                ADD COLUMN IF NOT EXISTS agent_label TEXT
            """)

            for table in (
                "vnb_mutation_cases",
                "vnb_submission_cases",
                "vnb_mutation_events",
                "operator_events",
                "invoice_query_messages",
                "invoice_query_events",
                "invoice_lifecycle_events",
                "sdat_ingestion_runs",
            ):
                cur.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS actor JSONB")

            cur.execute("""
                CREATE TABLE IF NOT EXISTS agent_confirmation_requests (
                    request_id TEXT PRIMARY KEY,
                    community_id TEXT NOT NULL REFERENCES communities(community_id),
                    client_id TEXT NOT NULL REFERENCES operator_api_clients(id),
                    kind TEXT NOT NULL CHECK (kind IN ('formation','membership')),
                    identity TEXT NOT NULL,
                    command JSONB NOT NULL,
                    canonical_payload JSONB NOT NULL,
                    payload_fingerprint TEXT NOT NULL CHECK (length(payload_fingerprint)=64),
                    adapter_key TEXT NOT NULL,
                    preview JSONB NOT NULL,
                    actor JSONB NOT NULL,
                    state TEXT NOT NULL DEFAULT 'awaiting_confirmation'
                        CHECK (state IN ('awaiting_confirmation','confirmed','expired','rejected')),
                    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                    expires_at TIMESTAMPTZ NOT NULL DEFAULT now() + interval '72 hours',
                    confirmed_by TEXT,
                    result JSONB,
                    rejected_by TEXT,
                    rejected_at TIMESTAMPTZ,
                    UNIQUE (community_id,kind,identity),
                    CHECK ((state='confirmed') = (confirmed_by IS NOT NULL AND result IS NOT NULL))
                )
            """)
            # #1065: an administrator can reject a pending request. The
            # rejection keeps the identity bound, like an expired request.
            # Tables created before it get the columns and constraints here.
            cur.execute(
                "ALTER TABLE agent_confirmation_requests ADD COLUMN IF NOT EXISTS rejected_by TEXT"
            )
            cur.execute(
                "ALTER TABLE agent_confirmation_requests ADD COLUMN IF NOT EXISTS rejected_at TIMESTAMPTZ"
            )
            cur.execute(
                "ALTER TABLE agent_confirmation_requests DROP CONSTRAINT IF EXISTS agent_confirmation_requests_state_check"
            )
            cur.execute(
                "ALTER TABLE agent_confirmation_requests ADD CONSTRAINT agent_confirmation_requests_state_check CHECK (state IN ('awaiting_confirmation','confirmed','expired','rejected'))"
            )
            cur.execute(
                "ALTER TABLE agent_confirmation_requests DROP CONSTRAINT IF EXISTS agent_confirmation_requests_rejection_check"
            )
            cur.execute(
                "ALTER TABLE agent_confirmation_requests ADD CONSTRAINT agent_confirmation_requests_rejection_check CHECK ((state='rejected') = (rejected_by IS NOT NULL AND rejected_at IS NOT NULL))"
            )

            cur.execute("""
                CREATE TABLE IF NOT EXISTS oauth_codes (
                    code_hash TEXT PRIMARY KEY,
                    payload JSONB NOT NULL,
                    expires_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP + INTERVAL '60 seconds'
                );
                CREATE TABLE IF NOT EXISTS oauth_grants (
                    id TEXT PRIMARY KEY REFERENCES operator_api_clients(id) ON DELETE CASCADE,
                    token_hash TEXT UNIQUE NOT NULL,
                    payload JSONB NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    expires_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP + INTERVAL '300 seconds',
                    revoked_at TIMESTAMPTZ
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS oauth_refresh_tokens (
                    token_hash TEXT PRIMARY KEY,
                    grant_id TEXT NOT NULL REFERENCES oauth_grants(id) ON DELETE CASCADE,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    expires_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP + INTERVAL '30 days',
                    used_at TIMESTAMPTZ
                );
                CREATE INDEX IF NOT EXISTS oauth_refresh_grant_idx
                    ON oauth_refresh_tokens(grant_id);
                ALTER TABLE oauth_grants ADD COLUMN IF NOT EXISTS last_used_at TIMESTAMPTZ;
                ALTER TABLE oauth_grants ADD COLUMN IF NOT EXISTS downstream_hash TEXT
            """)
            # The VNB process directory is private to OpenLEG admins. Fact
            # versions are append-only; a contact case source gains its
            # foreign key when contact cases exist.
            cur.execute("""
                CREATE TABLE IF NOT EXISTS vnb_process_entries (
                    entry_id SERIAL PRIMARY KEY,
                    vnb_name TEXT NOT NULL CHECK (length(btrim(vnb_name)) BETWEEN 1 AND 200),
                    elcom_operator_name TEXT
                        CHECK (elcom_operator_name IS NULL
                               OR length(btrim(elcom_operator_name)) BETWEEN 1 AND 200),
                    created_by TEXT NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
                );
                CREATE UNIQUE INDEX IF NOT EXISTS vnb_process_entries_name_idx
                    ON vnb_process_entries (lower(btrim(vnb_name)));
                CREATE TABLE IF NOT EXISTS vnb_process_facts (
                    fact_id SERIAL PRIMARY KEY,
                    entry_id INTEGER NOT NULL REFERENCES vnb_process_entries(entry_id),
                    kind TEXT NOT NULL CHECK (kind IN (
                        'filing_channel','digital_filing_accepted',
                        'digital_signature_accepted','sdat_capability','sdat_channel',
                        'shared_portal','contact_page')),
                    version INTEGER NOT NULL CHECK (version >= 1),
                    value TEXT NOT NULL CHECK (length(btrim(value)) BETWEEN 1 AND 500),
                    source_kind TEXT NOT NULL
                        CHECK (source_kind IN ('url','admin_note','contact_case')),
                    source_url TEXT CHECK (length(source_url) <= 500),
                    source_note TEXT CHECK (length(source_note) <= 2000),
                    source_case_id TEXT,
                    observed_on DATE NOT NULL,
                    verification_status TEXT NOT NULL
                        CHECK (verification_status IN ('unverified','confirmed_by_vnb','outdated')),
                    recorded_by TEXT NOT NULL,
                    recorded_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                    UNIQUE (entry_id, kind, version),
                    CHECK ((source_kind = 'url') = (source_url IS NOT NULL)),
                    CHECK ((source_kind = 'admin_note') = (source_note IS NOT NULL)),
                    CHECK ((source_kind = 'contact_case') = (source_case_id IS NOT NULL))
                );
                CREATE TABLE IF NOT EXISTS vnb_process_links (
                    community_id VARCHAR(64) PRIMARY KEY
                        REFERENCES communities(community_id) ON DELETE CASCADE,
                    entry_id INTEGER NOT NULL REFERENCES vnb_process_entries(entry_id),
                    linked_by TEXT NOT NULL,
                    linked_at TIMESTAMPTZ NOT NULL DEFAULT now()
                );
                CREATE INDEX IF NOT EXISTS vnb_process_links_entry_idx
                    ON vnb_process_links (entry_id)
            """)
            cur.execute("""
                CREATE OR REPLACE FUNCTION reject_vnb_process_fact_mutation()
                RETURNS trigger AS $$
                BEGIN
                    RAISE EXCEPTION 'VNB process facts are append-only';
                END;
                $$ LANGUAGE plpgsql
            """)
            cur.execute(
                "DROP TRIGGER IF EXISTS vnb_process_facts_append_only ON vnb_process_facts"
            )
            cur.execute("""
                CREATE TRIGGER vnb_process_facts_append_only
                BEFORE UPDATE OR DELETE OR TRUNCATE ON vnb_process_facts
                FOR EACH STATEMENT EXECUTE FUNCTION reject_vnb_process_fact_mutation()
            """)
            cur.execute("SELECT current_schema() = 'public' AS is_public")
            if cur.fetchone()["is_public"]:
                install_archive_sequence_function(cur)
            logger.info("[DB] Tables and indexes created successfully")


def create_tables(connection=None):
    """Create tables and indexes, then run inline idempotent migrations."""
    from psycopg2.errors import DeadlockDetected, LockNotAvailable

    if connection is not None:
        # The migration runner owns the transaction and records the release
        # revision and grants only after the schema and backfills succeed.
        _create_base_schema(connection)
        with connection.cursor(cursor_factory=RealDictCursor) as cur:
            _apply_metering_reading_provenance(connection, cur, phased=False)
        return

    for attempt in range(_SCHEMA_LOCK_ATTEMPTS):
        try:
            _create_base_schema()
            _migrate_metering_reading_provenance()
            break
        except (LockNotAvailable, DeadlockDetected):
            if attempt + 1 == _SCHEMA_LOCK_ATTEMPTS:
                raise
    logger.info("[DB] Tables and indexes created successfully")


def _has_reading_provenance_key(cur):
    cur.execute("""
        SELECT 1 FROM pg_constraint
        WHERE conrelid = 'metering_point_readings'::regclass
          AND conname = 'mpr_interval_source_key'
    """)
    return cur.fetchone() is not None


_READING_PROVENANCE_VIEW_VERSION = "Restored readings require territory evidence"


def _has_current_reading_provenance_view(cur):
    cur.execute("""
        SELECT obj_description(to_regclass('eligible_metering_point_readings'), 'pg_class')
               AS version
    """)
    return cur.fetchone()["version"] == _READING_PROVENANCE_VIEW_VERSION


def _migrate_metering_reading_provenance():
    # Serialize this migration across commits. Release the importer gate before
    # the concurrent index build so PostgreSQL can wait out existing snapshots.
    with _get_connection() as conn, conn.cursor(cursor_factory=RealDictCursor) as cur:
        _set_schema_lock_timeout(cur)
        cur.execute("SELECT pg_advisory_lock(hashtext('metering-reading-provenance'))")
        try:
            _apply_metering_reading_provenance(conn, cur, phased=True)
        finally:
            conn.rollback()
            cur.execute(
                "SELECT pg_advisory_unlock(hashtext('metering-reading-provenance'))"
            )


def _apply_metering_reading_provenance(conn, cur, *, phased):
    needs_key = not _has_reading_provenance_key(cur)
    if not _has_columns(
        cur,
        "metering_point_readings",
        "source_territory",
        "restored_community_id",
        "operator_territory",
    ):
        _lock_sdat_schema(cur)
        cur.execute("""
            ALTER TABLE metering_point_readings
                ADD COLUMN IF NOT EXISTS source_territory VARCHAR(64),
                ADD COLUMN IF NOT EXISTS restored_community_id VARCHAR(64),
                ADD COLUMN IF NOT EXISTS operator_territory VARCHAR(64)
        """)
    cur.execute("""
        SELECT pg_get_expr(d.adbin, d.adrelid) AS default_expression
        FROM pg_attribute a
        LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
        WHERE a.attrelid = 'metering_point_readings'::regclass
          AND a.attname = 'imported_at' AND NOT a.attisdropped
    """)
    if cur.fetchone()["default_expression"] != "statement_timestamp()":
        _lock_sdat_schema(cur)
        cur.execute("""
            ALTER TABLE metering_point_readings
            ALTER COLUMN imported_at SET DEFAULT statement_timestamp()
        """)
    if not _has_current_reading_provenance_view(cur):
        _lock_sdat_schema(cur)
        cur.execute("""
            CREATE OR REPLACE VIEW eligible_metering_point_readings AS
            SELECT r.id, r.metering_point_id, r.direction, r.measured_at,
                   r.resolution_minutes, r.total_kwh, r.grid_kwh, r.community_kwh,
                   r.source_document_id, r.imported_at, r.source_territory,
                   mp.community_id, mp.building_id, r.restored_community_id,
                   r.operator_territory
            FROM metering_point_readings r
            JOIN metering_points mp USING (metering_point_id)
            LEFT JOIN communities leg ON leg.community_id = mp.community_id
            LEFT JOIN buildings admin ON admin.building_id = leg.admin_building_id
            LEFT JOIN sdat_imports ledger ON ledger.document_id = r.source_document_id
            WHERE (r.restored_community_id IS NULL OR r.restored_community_id = mp.community_id)
              AND (
                  r.source_territory = admin.city_id
                  OR (r.source_territory IS NULL
                      AND ledger.admitted_content_sha256 IS NULL
                      AND (
                          ledger.admitted_territory = admin.city_id
                          OR (ledger.admitted_territory IS NULL
                              AND r.operator_territory = admin.city_id)
                      )
                      AND NOT EXISTS (
                          SELECT 1 FROM vnb_calculated_values_deliveries evidence
                          WHERE evidence.vnb_case_id = r.source_document_id
                            AND evidence.format_version = 'e66/1' AND evidence.status = 'accepted'
                            AND evidence.territory IS DISTINCT FROM admin.city_id
                      ))
              )
        """)
        cur.execute(
            "COMMENT ON VIEW eligible_metering_point_readings IS %s",
            (_READING_PROVENANCE_VIEW_VERSION,),
        )
    if phased:
        conn.commit()
    _set_schema_lock_timeout(cur)
    _recover_sdat_ledger_territories(cur)
    if phased:
        conn.commit()
    _backfill_reading_provenance(conn, cur, phased=phased)
    if needs_key:
        if phased:
            _build_reading_provenance_index(conn, cur)
            _lock_sdat_schema(cur)
        else:
            _ensure_reading_provenance_index(cur, concurrent=False)
        cur.execute("""
            ALTER TABLE metering_point_readings
                DROP CONSTRAINT IF EXISTS
                    metering_point_readings_metering_point_id_direction_measure_key,
                ADD CONSTRAINT mpr_interval_source_key
                    UNIQUE USING INDEX mpr_interval_source_key
        """)
    if phased:
        conn.commit()


def _recover_sdat_ledger_territories(cur):
    # Accepted E66 evidence has a validated physical document ID, also used
    # by the ledger. Recover old rows even when the schema is already current.
    cur.execute("""
        WITH calculated AS (
            SELECT vnb_case_id AS document_id, min(territory) AS territory
            FROM vnb_calculated_values_deliveries
            WHERE format_version = 'e66/1' AND status = 'accepted'
            GROUP BY vnb_case_id HAVING count(DISTINCT territory) = 1
        )
        UPDATE sdat_imports ledger SET admitted_territory = calculated.territory
        FROM calculated
        WHERE ledger.document_id = calculated.document_id
          AND ledger.admitted_territory IS NULL
    """)


def _build_reading_provenance_index(conn, cur):
    # PostgreSQL leaves an invalid index if a concurrent build is interrupted.
    conn.autocommit = True
    cur.execute("SHOW lock_timeout")
    previous_timeout = cur.fetchone()["lock_timeout"]
    try:
        cur.execute(
            "SELECT set_config('lock_timeout', %s, false)", (_SCHEMA_LOCK_TIMEOUT,)
        )
        _ensure_reading_provenance_index(cur, concurrent=True)
    finally:
        try:
            cur.execute(
                "SELECT set_config('lock_timeout', %s, false)", (previous_timeout,)
            )
        finally:
            conn.autocommit = False


def _ensure_reading_provenance_index(cur, *, concurrent):
    modifier = "CONCURRENTLY" if concurrent else ""
    cur.execute("""
        SELECT indisvalid FROM pg_index
        WHERE indexrelid = to_regclass('mpr_interval_source_key')
    """)
    index = cur.fetchone()
    if index is not None and not index["indisvalid"]:
        cur.execute(f"DROP INDEX {modifier} mpr_interval_source_key")
    if index is None or not index["indisvalid"]:
        cur.execute(f"""
            CREATE UNIQUE INDEX {modifier} mpr_interval_source_key
            ON metering_point_readings (metering_point_id, direction, measured_at, source_territory)
            NULLS NOT DISTINCT
        """)


def _backfill_reading_provenance(conn, cur, *, phased):
    # A scheduled admission authenticates the rows written from its hashed
    # file. Other rows sharing that document ID cannot inherit its territory.
    _set_schema_lock_timeout(cur)
    cur.execute("""
        SELECT min(r.id) AS first_id, max(r.id) AS last_id
        FROM metering_point_readings r
        JOIN sdat_imports ledger ON ledger.document_id = r.source_document_id
        WHERE r.source_territory IS NULL AND ledger.admitted_territory IS NOT NULL
          AND ledger.admitted_content_sha256 IS NULL
    """)
    bounds = cur.fetchone()
    if phased:
        conn.commit()
    first_id, last_id = bounds["first_id"], bounds["last_id"]
    while first_id is not None and first_id <= last_id:
        _lock_sdat_schema(cur)
        cur.execute(
            """
            WITH batch AS MATERIALIZED (
                SELECT id FROM metering_point_readings
                WHERE id BETWEEN %s AND %s ORDER BY id LIMIT %s
            ), updated AS (
                UPDATE metering_point_readings r
                SET source_territory = ledger.admitted_territory
                FROM batch, sdat_imports ledger
                WHERE r.id = batch.id AND ledger.document_id = r.source_document_id
                  AND ledger.admitted_territory IS NOT NULL AND r.source_territory IS NULL
                  AND ledger.admitted_content_sha256 IS NULL
                  AND NOT EXISTS (
                      SELECT 1 FROM metering_point_readings scoped
                      WHERE scoped.metering_point_id = r.metering_point_id
                        AND scoped.direction = r.direction AND scoped.measured_at = r.measured_at
                        AND scoped.source_territory = ledger.admitted_territory
                  )
            )
            SELECT max(id) AS last_id FROM batch
            """,
            (first_id, last_id, _READING_PROVENANCE_BATCH_SIZE),
        )
        end = cur.fetchone()["last_id"]
        if phased:
            conn.commit()
        first_id = end + 1 if end is not None else None
