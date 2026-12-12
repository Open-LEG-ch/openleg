# SPDX-License-Identifier: AGPL-3.0-or-later
"""
PostgreSQL Database Layer for OpenLEG
Replaces JSON file persistence with proper database storage.
"""

import logging
import os
import threading
from contextlib import contextmanager

import release_mode

logger = logging.getLogger(__name__)

# Check for psycopg2
try:
    from psycopg2 import pool  # type: ignore
    from psycopg2.extras import RealDictCursor  # type: ignore

    from store.schema_migrations import DatabaseStartupError, prepare_runtime

    HAS_POSTGRES = True
except ImportError:
    HAS_POSTGRES = False
    logger.warning("[DB] psycopg2 not installed, PostgreSQL features disabled")

# Database configuration
DATABASE_URL = os.getenv("DATABASE_URL", "")
DB_POOL_MIN = int(os.getenv("DB_POOL_MIN", "2"))
DB_POOL_MAX = int(os.getenv("DB_POOL_MAX", "10"))

# Connection pool
_connection_pool = None
# Process that created _connection_pool. With gunicorn --preload that is the
# master, and every worker inherits its sockets; get_connection reopens there.
_pool_pid = None
# Pools inherited across fork(), kept referenced so they are never closed or
# garbage collected here: that would end sessions the parent still owns.
_inherited_pools: list[object] = []
_pool_lock = threading.Lock()
# Serialises pool creation: a failed concurrent init must not restore an older
# pool over one another thread just installed.
_init_lock = threading.RLock()


def init_db():
    """Initialize database connection pool and create tables if needed."""
    global _connection_pool, _pool_pid
    read_only = release_mode.read_only_enabled()

    if not HAS_POSTGRES:
        logger.warning("[DB] PostgreSQL not available, using fallback JSON storage")
        return False

    if not DATABASE_URL:
        logger.warning("[DB] DATABASE_URL not set, using fallback JSON storage")
        return False

    with _init_lock:
        previous_pool, previous_pid = _connection_pool, _pool_pid
        new_pool = None
        ready = False
        try:
            new_pool = pool.ThreadedConnectionPool(
                DB_POOL_MIN, DB_POOL_MAX, DATABASE_URL, cursor_factory=RealDictCursor
            )
            _connection_pool = new_pool
            _pool_pid = os.getpid()
            logger.info(
                f"[DB] Connection pool created (min={DB_POOL_MIN}, max={DB_POOL_MAX})"
            )

            with get_connection() as conn:
                prepare_runtime(conn, read_only=read_only)
            ready = True
            if previous_pool is not None and previous_pid == _pool_pid:
                previous_pool.closeall()
            return True
        except DatabaseStartupError:
            raise
        except Exception as e:
            logger.error(f"[DB] Failed to initialize database: {e}")
            return False
        finally:
            if not ready and new_pool is not None:
                new_pool.closeall()
                _connection_pool, _pool_pid = previous_pool, previous_pid


@contextmanager
def get_connection():
    """Get a database connection from the pool."""
    global _connection_pool, _pool_pid
    read_only = release_mode.read_only_enabled()
    if _pool_pid is not None and _pool_pid != os.getpid():
        with _pool_lock:
            if _pool_pid != os.getpid():
                _inherited_pools.append(_connection_pool)
                _connection_pool = pool.ThreadedConnectionPool(
                    DB_POOL_MIN,
                    DB_POOL_MAX,
                    DATABASE_URL,
                    cursor_factory=RealDictCursor,
                )
                _pool_pid = os.getpid()
                logger.info(f"[DB] Connection pool reopened in process {_pool_pid}")
    conn = None
    connection_pool = _connection_pool
    try:
        conn = connection_pool.getconn()
        if read_only or getattr(conn, "readonly", None) is True:
            conn.set_session(readonly=read_only)
        yield conn
        conn.commit()
    except Exception:
        # A caller may close a connection it cannot return safely.
        if conn and not conn.closed:
            conn.rollback()
        raise
    finally:
        if conn:
            connection_pool.putconn(conn)


def _create_tables():
    """Create database tables if they don't exist."""
    create_tables()


_db_initialized = False


def is_db_available() -> bool:
    """Check if PostgreSQL database is available."""
    global _db_initialized
    read_only = release_mode.read_only_enabled()
    if not _db_initialized:
        with _init_lock:
            if not _db_initialized:
                _db_initialized = init_db()
                if _db_initialized and not read_only:
                    try:
                        seed_default_tenant()
                    except Exception as e:
                        logger.warning(f"[DB] Could not seed default tenant: {e}")
    return _db_initialized and _connection_pool is not None


# ---------------------------------------------------------------------------
# Per-domain repository re-exports.
#
# Storage code for self-contained domains lives in `store/` and resolves the
# connection seam via `database.get_connection`. We re-export here so legacy
# callers (`import database as db; db.get_pv_profiles()`) and existing tests
# that monkeypatch `database.get_connection` keep working unchanged. The import
# is at module end to avoid a circular import (store.ranking imports database).
# ---------------------------------------------------------------------------
from store import operator_api as _operator_api
from store import operator_operations as _operator_operations
from store import vnb_exchange as _vnb_exchange
from store.access_token import (  # noqa: F401
    consume_dashboard_access_token,
    consume_municipality_access_token,
    revoke_dashboard_access_tokens,
    revoke_municipality_access_tokens,
    save_dashboard_access_token,
    save_municipality_access_token,
)
from store.analytics import get_stats, track_event  # noqa: F401
from store.api_client import (  # noqa: F401
    get_api_client_by_key,
    get_api_usage_count,
    save_api_client,
    track_api_usage,
)
from store.battery import get_battery, save_battery  # noqa: F401
from store.billing import (  # noqa: F401
    BillingPolicyConflict,
    BillingStoreError,
    cancel_invoice,
    complete_invoice_delivery,
    confirm_invoice_delivery,
    correct_invoice,
    count_billing_period_veracity_flags,
    fail_invoice_delivery,
    get_active_communities,
    get_bank_statement_summary,
    get_billing_period,
    get_billing_period_for_window,
    get_billing_policy,
    get_community_billing_ledger,
    get_community_billing_progress,
    get_community_for_building,
    get_invoice_for_participant,
    get_invoices_for_participant,
    has_community_invoices,
    list_bank_statement_entries,
    list_billing_draft_items,
    list_billing_periods,
    list_billing_policies,
    list_community_billing_periods,
    list_community_invoice_events,
    list_community_invoice_payment_rows,
    list_community_invoices,
    list_invoice_events,
    page_community_invoices,
    page_open_payment_invoices,
    prepare_invoice_delivery,
    read_payment_duplicate_review,
    reconcile_bank_statement,
    record_billing_period_preparer,
    record_invoice_payment,
    save_billing_period,
    save_billing_policy,
)
from store.billing import confirm_payment as confirm_operator_payment_match  # noqa: F401
from store.building import (  # noqa: F401
    NEIGHBOR_BOX_HALF_WIDTH_KM,
    VerifiedRegistrationConflict,
    delete_building,
    get_all_building_profiles,
    get_all_buildings,
    get_building,
    get_building_by_email,
    get_building_for_dashboard,
    get_neighbor_count_near,
    get_operator_building_profiles,
    save_building,
    update_building_verified,
)
from store.calculated_values import (  # noqa: F401
    CalculatedValuesLifecycleConflict,
    CalculatedValuesLifecycleMissing,
    find_overlapping_calculated_values,
    get_calculated_values_community,
    get_validated_calculated_values,
    ingest_e66_calculated_values,
    list_calculated_values_deliveries,
    record_calculated_meter_assignment,
    save_calculated_values_delivery,
    withdraw_calculated_values_delivery,
)
from store.cluster import (  # noqa: F401
    save_cluster,
    save_cluster_info,
)
from store.consent import (  # noqa: F401
    count_consented_buildings,
    get_data_consent,
    save_data_consent,
)
from store.correspondence import (  # noqa: F401
    get_correspondence_attachment,
    list_correspondence,
    log_correspondence,
)
from store.dashboard_profile import (  # noqa: F401
    update_dashboard_profile,
    update_recipient_locale,
)
from store.document import (  # noqa: F401
    get_leg_document,
    list_leg_documents,
    store_leg_document,
    update_document_signing_status,
)
from store.email_queue import (  # noqa: F401
    cancel_emails_for_building,
    cleanup_finished_emails,
    get_email_stats,
    get_pending_emails,
    mark_email_failed,
    mark_email_sent,
    schedule_email,
)
from store.formation import (  # noqa: F401
    confirm_invited_member,
    count_confirmed_members,
    create_community_record,
    fetch_community_viewer_membership,
    fetch_community_with_members,
    fetch_nearby_consenting_neighbours,
    fetch_user_communities,
    insert_invited_member,
    mark_formation_started,
    set_community_dual_control,
    set_member_access_roles,
    submit_community_to_dso,
)
from store.formation_activation import (  # noqa: F401
    ActivationConflict,
    ActivationDenied,
    activate_community,
    record_vnb_start_confirmation,
)
from store.formation_documents import replace_leg_document_bundle  # noqa: F401
from store.formation_signatures import (  # noqa: F401
    SignatureConflict,
    SignatureDenied,
    formation_signature_bundle,
    record_formation_signature,
    validate_formation_signature_receipts,
)
from store.interest import (  # noqa: F401
    InterestReadUnavailable,
    cleanup_expired_interest,
    get_interest_count,
    get_interest_counts_by_bfs,
    get_municipality_interest_summary,
    get_operator_interest_counts,
    get_operator_interest_records,
    get_verified_interest_recipient_preferences,
    get_verified_interest_recipients,
    save_coverage_request,
    verify_coverage_request,
)
from store.invoice_identity import InvoiceRegistrationMismatch  # noqa: F401
from store.invoice_query import (  # noqa: F401
    add_invoice_query_message,
    get_invoice_query_attachment,
    invoice_id_for_query,
    list_invoice_queries,
    open_invoice_query,
    respond_operator_invoice_case,
    update_invoice_query,
)
from store.meter import (  # noqa: F401
    get_meter_reading_stats,
    get_meter_readings,
    save_meter_readings,
)
from store.metering import (  # noqa: F401
    get_billable_period_snapshot,
    get_building_period_readings,
    get_community_metering_points,
    get_metering_point,
    get_metering_point_reading_stats,
    get_metering_point_readings,
    get_metering_points,
    get_period_readings,
    get_sdat_import,
    get_sdat_import_binding_failures,
    get_sdat_import_index,
    get_sdat_point_territories,
    get_sdat_veracity_flags,
    get_unassigned_period_metering_point_ids,
    lock_sdat_import,
    record_sdat_import,
    record_sdat_veracity_flags,
    save_metering_point_readings,
    upsert_metering_points,
)
from store.municipality import (  # noqa: F401
    get_all_municipalities,
    get_approved_municipality_claim,
    get_approved_municipality_claims_by_email,
    get_municipality,
    get_municipality_by_admin_email,
    list_municipality_claims_for_review,
    review_municipality_claim,
    save_municipality,
    submit_municipality_claim,
    update_municipality_status,
)
from store.ops import (  # noqa: F401
    get_lea_reports,
    get_ops_snapshots,
    save_lea_report,
    save_ops_snapshot,
)
from store.profile import (  # noqa: F401
    MunicipalityProfileUnavailable,
    get_all_elcom_tariffs,
    get_all_municipality_profile_bfs_numbers,
    get_all_municipality_profiles,
    get_elcom_tariffs,
    get_municipality_profile,
    get_profile_bfs_missing_elcom_tariffs,
    get_sonnendach_municipal,
    lock_municipality_refresh,
    mark_leg_value_gap_stale,
    municipality_refresh_transaction,
    save_elcom_tariffs,
    save_elcom_tariffs_with_readback,
    save_municipality_profile,
    save_sonnendach_municipal,
    search_municipality_profiles,
)
from store.public_data import (  # noqa: F401
    decide_public_data_hold,
    find_public_data_holds,
    find_reporter_municipality_hold_scopes,
    find_reporter_relabel_holds,
    get_forecast_release_intent,
    get_public_data_hold,
    list_public_data_holds,
    lock_public_data_alert,
    lock_public_data_bulk,
    public_data_baseline,
    public_data_release_matches,
    public_data_transaction,
    published_reporter_cantons,
    read_public_data_payload,
    record_public_data_alert,
    reporter_write_baseline_rows,
    save_public_data_hold,
    set_forecast_release_attempt,
    set_forecast_release_intent,
    set_public_data_delivery_id,
)
from store.ranking import (  # noqa: F401
    get_municipality_pv_panel,
    get_pv_movers,
    get_pv_profiles,
    save_municipality_pv_panel,
    upsert_municipality_pv,
)
from store.referral import (  # noqa: F401
    get_building_by_referral_code,
    get_referral_code,
    get_referral_leaderboard,
    get_referral_stats,
)
from store.registry import (  # noqa: F401
    PublicRegistryUnavailable,
    get_registry_entries_needing_verification,
    get_registry_entry,
    get_registry_entry_by_claim_token,
    get_registry_entry_by_slug,
    get_registry_entry_by_verification_token,
    get_registry_pending_count,
    list_registry_entries,
    list_registry_entries_needing_municipality,
    mark_registry_entry_claimed,
    mark_registry_entry_verified,
    publish_registry_entry,
    read_public_registry,
    save_registry_entry,
    set_registry_claim_token,
    set_registry_verification_token,
    update_registry_entry_moderation,
)
from store.schema import create_tables
from store.sdat_ingestion import (  # noqa: F401
    acquire_sdat_ingestion_lock,
    check_sdat_party_eics,
    list_sdat_ingestion_schedules,
    list_sdat_sender_eics,
    record_sdat_ingestion_run,
    release_sdat_ingestion_lock,
    set_sdat_sender_eics,
    upsert_sdat_ingestion_schedule,
)
from store.sdat_replies import reply_summary as sdat_reply_summary  # noqa: F401
from store.tenant import (  # noqa: F401
    get_all_active_tenants,
    get_tenant_by_territory,
    seed_default_tenant,
    upsert_tenant,
)
from store.token import (  # noqa: F401
    ProfileDeletionPreparationError,
    VerificationConflict,
    confirm_building_interest,
    confirm_profile_deletion,
    create_coverage_deletion_tokens,
    delete_tokens_for_building,
    get_deletion_recipient_locale,
    get_token,
    save_token,
    use_token,
)
from store.utility import (  # noqa: F401
    clear_utility_magic_token,
    consume_utility_access_token,
    consume_utility_magic_token,
    get_all_utility_clients,
    get_utility_client,
    get_utility_client_by_email,
    get_utility_client_by_magic_token,
    get_utility_client_stats,
    save_utility_access_token,
    save_utility_client,
    set_utility_magic_token,
    update_utility_client_locale,
    update_utility_client_status,
)
from store.utility_intake import CAPABILITIES as UTILITY_INTAKE_CAPABILITIES  # noqa: F401
from store.utility_intake import UtilityIntakeScopeInvalid  # noqa: F401
from store.utility_intake import create as create_utility_intake_credential  # noqa: F401
from store.utility_intake import (  # noqa: F401
    get_for_authentication as get_utility_intake_credential,
)
from store.utility_intake import (  # noqa: F401
    list_credentials as list_utility_intake_credentials,
)
from store.utility_intake import (  # noqa: F401
    list_intake_events as list_utility_intake_events,
)
from store.utility_intake import record_intake as record_utility_intake  # noqa: F401
from store.utility_intake import revoke as revoke_utility_intake_credential  # noqa: F401
from store.utility_intake import rotate as rotate_utility_intake_credential  # noqa: F401

OperatorCredentialLimitReached = _operator_api.CredentialLimitReached
create_operator_api_client = _operator_api.create_client
claim_operator_api_usage = _operator_api.claim_usage
create_operator_event = _operator_api.create_event
get_operator_api_client_by_token_hash = _operator_api.get_client_by_token_hash
operator_creator_is_confirmed_admin = _operator_api.creator_is_confirmed_admin
get_pending_webhook_deliveries = _operator_api.get_pending_deliveries
get_operator_webhook_delivery_context = _operator_api.delivery_context
list_operator_api_clients = _operator_api.list_clients
list_operator_webhook_deliveries = _operator_api.list_deliveries
list_community_operator_events = _operator_api.list_events
release_webhook_delivery = _operator_api.release_delivery
record_webhook_attempt = _operator_api.record_attempt
record_operator_api_usage = _operator_api.record_usage
revoke_operator_api_client = _operator_api.revoke_client
rotate_operator_api_client = _operator_api.rotate_client
retry_operator_webhook_delivery = _operator_api.retry_delivery
get_operator_api_usage_count = _operator_api.usage_count

VnbExchangeStoreError = _vnb_exchange.VnbExchangeStoreError
VnbSubmissionConflict = _vnb_exchange.VnbSubmissionConflict
claim_vnb_submission = _vnb_exchange.claim
get_vnb_submission_case = _vnb_exchange.get_case
get_vnb_manual_package = _vnb_exchange.get_manual_package
list_vnb_submission_cases = _vnb_exchange.list_cases
mark_vnb_manual_delivered = _vnb_exchange.mark_manual_delivered
record_vnb_submission_outcome = _vnb_exchange.record_outcome
get_vnb_mutation = _vnb_exchange.get_mutation
record_vnb_submission_response = _vnb_exchange.record_submission_response
claim_vnb_mutation = _vnb_exchange.claim_mutation
record_vnb_mutation_outcome = _vnb_exchange.record_mutation_outcome
list_vnb_mutations = _vnb_exchange.list_mutations
get_vnb_mutation_manual_package = _vnb_exchange.get_mutation_manual_package
mark_vnb_mutation_manual_delivered = _vnb_exchange.mark_mutation_manual_delivered
record_vnb_mutation_response = _vnb_exchange.record_mutation_response
list_operator_metering_jobs = _operator_operations.list_metering_jobs
get_operator_ingestion_retry = _operator_operations.get_ingestion_retry
claim_operator_ingestion_retry = _operator_operations.claim_ingestion_retry
complete_operator_ingestion_retry = _operator_operations.complete_ingestion_retry
release_operator_ingestion_retry = _operator_operations.release_ingestion_retry
list_operator_calculated_deliveries = _operator_operations.list_calculated_deliveries
list_operator_billing_periods = _operator_operations.list_periods
list_operator_invoices = _operator_operations.list_invoices
list_operator_invoice_cases = _operator_operations.list_cases
list_operator_payment_matches = _operator_operations.list_payments

from store import agent_confirmation as _agent_confirmation
from store import oauth as _oauth
from store import verein_meetups as _verein_meetups
from store.advisories import (  # noqa: F401
    append_advisory_revision,
    create_advisory,
    get_advisory_history,
    get_advisory_source_policy,
    get_equipment_advisories,
    list_advisory_catalog,
    list_advisory_source_reviews,
    publish_advisory_revision,
    record_advisory_source_review,
    record_equipment_advisory_action,
    set_advisory_source_policy,
)

create_agent_confirmation_request = _agent_confirmation.create_request
get_agent_confirmation_request = _agent_confirmation.get_request
list_open_agent_confirmation_requests = _agent_confirmation.list_open_requests
find_agent_mutation_confirmation = _agent_confirmation.find_mutation_request
find_settled_agent_mutation_request = _agent_confirmation.find_settled_mutation_request
agent_confirmation = _agent_confirmation.confirmation
expire_agent_confirmation_requests = _agent_confirmation.expire_requests
reject_agent_confirmation_request = _agent_confirmation.reject

from store.equipment import (  # noqa: F401
    create_equipment,
    delete_equipment,
    get_equipment,
    list_equipment,
    update_equipment,
)
from store.telemetry import acknowledge_notice as acknowledge_telemetry_notice  # noqa: F401
from store.telemetry import change as change_telemetry_installation  # noqa: F401
from store.telemetry import charge_ingestion as charge_telemetry_ingestion  # noqa: F401
from store.telemetry import enroll as enroll_telemetry_installation  # noqa: F401
from store.telemetry import ingest as ingest_telemetry_samples  # noqa: F401
from store.telemetry import list_installations as list_telemetry_installations  # noqa: F401
from store.telemetry import owner_overview as get_owner_telemetry_overview  # noqa: F401
from store.telemetry import shared_overview as get_shared_telemetry_overview  # noqa: F401
from store.verein import VereinDenied, VereinUnavailable  # noqa: F401
from store.verein import applicant_profile as get_verein_applicant_profile  # noqa: F401
from store.verein import application as get_verein_application  # noqa: F401
from store.verein import apply as submit_verein_application  # noqa: F401
from store.verein import confirm as confirm_verein_application  # noqa: F401
from store.verein import consume_applicant_access as consume_verein_applicant_access  # noqa: F401
from store.verein import decide as decide_verein_application  # noqa: F401
from store.verein import list_applications as list_verein_applications  # noqa: F401
from store.verein import list_member_requests as list_verein_member_requests  # noqa: F401
from store.verein import login as login_verein_reviewer  # noqa: F401
from store.verein import logout as logout_verein_reviewer  # noqa: F401
from store.verein import logout_applicant as logout_verein_applicant  # noqa: F401
from store.verein import pending_notifications as get_verein_notifications  # noqa: F401
from store.verein import provision_reviewer as provision_verein_reviewer  # noqa: F401
from store.verein import record_delivery as record_verein_delivery  # noqa: F401
from store.verein import record_payment as record_verein_payment  # noqa: F401
from store.verein import renew_dues as renew_verein_dues  # noqa: F401
from store.verein import request_applicant_access as request_verein_applicant_access  # noqa: F401
from store.verein import request_reminder as request_verein_reminder  # noqa: F401
from store.verein import resolve_member_request as resolve_verein_member_request  # noqa: F401
from store.verein import reviewer as get_verein_reviewer  # noqa: F401
from store.verein import revoke_reviewer as revoke_verein_reviewer  # noqa: F401
from store.verein import send_notification as send_verein_notification  # noqa: F401
from store.verein import submit_member_request as submit_verein_member_request  # noqa: F401
from store.verein import terminate as terminate_verein_membership  # noqa: F401

list_verein_meetups_for_review = _verein_meetups.list_for_review
publish_verein_meetup_notes = _verein_meetups.publish_notes
list_published_verein_meetups = _verein_meetups.published
save_verein_meetup = _verein_meetups.save
withdraw_verein_meetup_notes = _verein_meetups.withdraw_notes

from store.verein_finance import for_review as get_verein_finance_review  # noqa: F401
from store.verein_finance import history as get_verein_finance_history  # noqa: F401
from store.verein_finance import prepare as prepare_verein_finance_report  # noqa: F401
from store.verein_finance import publish as publish_verein_finance_report  # noqa: F401
from store.verein_finance import published as get_published_verein_finance  # noqa: F401
from store.verein_payments import active as get_active_verein_recipient  # noqa: F401
from store.verein_payments import approve as approve_verein_recipient  # noqa: F401
from store.verein_payments import prepare as prepare_verein_recipient  # noqa: F401
from store.verein_payments import review as get_verein_recipient_review  # noqa: F401
from store.verein_payments import withdraw as withdraw_verein_recipient  # noqa: F401

OAuthAdminLookupUnavailable = _oauth.AdminLookupUnavailable
save_oauth_code = _oauth.save_code
redeem_oauth_code = _oauth.redeem
introspect_oauth_token = _oauth.introspect

refresh_oauth_token = _oauth.refresh
list_oauth_grants = _oauth.list_grants
revoke_oauth_grant = _oauth.revoke

from store import vnb_process_directory as _vnb_process_directory
from store.workspace_attention import get_workspace_attention  # noqa: F401

VnbProcessEntryExists = _vnb_process_directory.DuplicateEntry
create_vnb_process_entry = _vnb_process_directory.create_entry
update_vnb_process_entry = _vnb_process_directory.update_entry
list_vnb_process_entries = _vnb_process_directory.list_entries
get_vnb_process_entry = _vnb_process_directory.get_entry
vnb_process_entry_exists = _vnb_process_directory.entry_exists
record_vnb_process_fact = _vnb_process_directory.record_fact
VnbProcessSourceCaseMissing = _vnb_process_directory.SourceCaseMissing
list_vnb_process_facts_citing_case = _vnb_process_directory.facts_citing_case
link_vnb_process_entry = _vnb_process_directory.link_community
unlink_vnb_process_entry = _vnb_process_directory.unlink_community
get_linked_vnb_process_facts = _vnb_process_directory.current_facts_for_community
