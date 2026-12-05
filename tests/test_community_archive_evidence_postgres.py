# SPDX-License-Identifier: AGPL-3.0-or-later
"""Preserve accepted VNB evidence across a clean operational archive restore."""

import hashlib
import json
import os
import secrets
from contextlib import contextmanager
from datetime import UTC, datetime
from urllib.parse import urlsplit, urlunsplit
from zoneinfo import ZoneInfo

import psycopg2
import psycopg2.extras
import psycopg2.pool
import pytest

import billing_approval
import billing_runner
import community_archive
import sdat_import
from tests import test_billing_precision_postgres as precision
from tests import test_e66_evidence_postgres as e66
from tests.sdat_import_helpers import (
    DOCUMENT_ID,
    FIXTURE_READINGS,
    OTHER_EIC,
    RECEIVER_EIC,
    SENDER_EIC,
    delivery,
)
from tests.test_sdat_import_postgres import POINTS, _register_point

interest_database = e66.interest_database
calculated_client = e66.calculated_client
assignment_request = e66.assignment_request
configured_e66 = e66.configured_e66
rounded_delivery = precision.rounded_delivery
pytestmark = pytest.mark.integration


@contextmanager
def clean_destination(db, monkeypatch):
    parsed = urlsplit(os.environ["DATABASE_URL"])
    name = "openleg_archive_evidence_" + secrets.token_hex(6)
    admin = psycopg2.connect(urlunsplit(parsed._replace(path="/postgres")))
    admin.autocommit = True
    pool = None
    try:
        with admin.cursor() as cur:
            cur.execute(f'CREATE DATABASE "{name}"')
        pool = psycopg2.pool.ThreadedConnectionPool(
            1,
            3,
            urlunsplit(parsed._replace(path=f"/{name}")),
            cursor_factory=psycopg2.extras.RealDictCursor,
        )
        with monkeypatch.context() as target_patch:
            target_patch.setattr(db, "_connection_pool", pool)
            target_patch.setattr(db, "_pool_pid", os.getpid())
            target_patch.setattr(db, "_db_initialized", True)
            db.create_tables()
            yield
    finally:
        if pool:
            pool.closeall()
        with admin.cursor() as cur:
            cur.execute(f'DROP DATABASE "{name}" WITH (FORCE)')
        admin.close()


def _configure_destination_eics(db, sender=SENDER_EIC):
    assert db.upsert_tenant("dietikon", {})
    assert db.set_sdat_sender_eics("dietikon", [sender], actor="test")


def test_accepted_e66_reference_survives_clean_database_archive(
    configured_e66, monkeypatch
):
    client, db, payload, source = configured_e66
    accepted = e66.post_e66(client, source)
    assert accepted.status_code == 201
    delivery_id = accepted.get_json()["id"]
    cid = payload["community_id"]
    start, end = (
        datetime.fromisoformat(payload[key]).astimezone(ZoneInfo("Europe/Zurich"))
        for key in ("period_start", "period_end")
    )
    with db.get_connection() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT * FROM vnb_calculated_values_deliveries WHERE id = %s",
            (delivery_id,),
        )
        expected = dict(cur.fetchone())
    original_reference = db.get_validated_calculated_values(cid, start, end)
    archive = community_archive.export_community_archive(cid)
    with clean_destination(db, monkeypatch):
        _configure_destination_eics(db)
        dry_run = community_archive.restore_community_archive(archive, dry_run=True)
        assert dry_run == {"valid": True, "errors": [], "conflicts": []}
        assert db.fetch_user_communities("member") == []
        restored = community_archive.restore_community_archive(archive)
        assert restored["valid"], restored
        assert db.get_validated_calculated_values(cid, start, end) == original_reference
        with db.get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT * FROM vnb_calculated_values_deliveries WHERE id = %s",
                (delivery_id,),
            )
            actual = dict(cur.fetchone())
        assert actual == expected
        assert bytes(actual["evidence_bytes"]) == source
        assert community_archive.restore_community_archive(archive)["restored"] is True


@pytest.mark.parametrize("configured_sender", [None, OTHER_EIC])
def test_restore_quarantines_unverified_e66_until_configuration_matches(
    configured_e66, monkeypatch, configured_sender
):
    client, db, payload, source = configured_e66
    accepted = e66.post_e66(client, source)
    assert accepted.status_code == 201
    delivery_id = accepted.get_json()["id"]
    cid = payload["community_id"]
    period = tuple(
        datetime.fromisoformat(payload[key]) for key in ("period_start", "period_end")
    )
    archive = community_archive.export_community_archive(cid)

    with clean_destination(db, monkeypatch):
        if configured_sender:
            _configure_destination_eics(db, configured_sender)
        restored = community_archive.restore_community_archive(archive)
        assert restored["restored"]
        assert db.get_validated_calculated_values(cid, *period) is None
        assert db.get_period_readings(cid, *period) == []
        assert db.get_sdat_import("SYNTHETIC-E66-1") is None
        status, reason = (
            ("eic_rejected", "sender_mismatch")
            if configured_sender
            else ("config_invalid", "sender_not_configured")
        )
        assert restored["quarantined_e66"] == [
            {"delivery_id": delivery_id, "status": status, "reason": reason}
        ]
        with db.get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT status, reason, content_sha256 FROM sdat_e66_rejections"
            )
            assert cur.fetchall() == [
                {
                    "status": status,
                    "reason": reason,
                    "content_sha256": hashlib.sha256(source).hexdigest(),
                }
            ]
            cur.execute("""
                SELECT nextval(pg_get_serial_sequence(
                    'vnb_calculated_values_deliveries', 'id'
                )) AS next_id
            """)
            assert cur.fetchone()["next_id"] > delivery_id
        _configure_destination_eics(db)
        restored = community_archive.restore_community_archive(archive)
        assert restored["restored"]
        assert "quarantined_e66" not in restored
        assert db.get_validated_calculated_values(cid, *period)["id"] == delivery_id
        assert db.get_period_readings(cid, *period)


@pytest.mark.parametrize("physical_sender", [SENDER_EIC, OTHER_EIC])
def test_restore_checks_physical_parties_when_admitted_bytes_differ(
    configured_e66, monkeypatch, physical_sender
):
    client, db, payload, source = configured_e66
    assert e66.post_e66(client, source).status_code == 201
    cid = payload["community_id"]
    period = tuple(
        datetime.fromisoformat(payload[key]) for key in ("period_start", "period_end")
    )
    archive = json.loads(community_archive.export_community_archive(cid))
    # The archived XML stays immutable when the physical ledger records a correction.
    ledger = archive["datasets"]["sdat_imports"][0]
    correction = e66.synthetic_e66(local="0.251", residual="0.749").replace(
        SENDER_EIC.encode(), physical_sender.encode()
    )
    ledger["sender_id"] = physical_sender
    ledger["admitted_content_sha256"] = hashlib.sha256(correction).hexdigest()
    _rehash(archive, "sdat_imports")

    with clean_destination(db, monkeypatch):
        _configure_destination_eics(db)
        restored = community_archive.restore_community_archive(json.dumps(archive))

        assert restored["restored"]
        if physical_sender == SENDER_EIC:
            assert "quarantined_e66" not in restored
            assert db.get_period_readings(cid, *period)
        else:
            assert restored.get("quarantined_e66") == [
                {
                    "document_id": ledger["document_id"],
                    "status": "eic_rejected",
                    "reason": "sender_mismatch",
                }
            ]
            assert db.get_metering_point_reading_stats()["total_readings"] == 0
            assert db.get_period_readings(cid, *period) == []


@pytest.mark.parametrize("state", ["draft", "corrected_issued"])
def test_billing_and_withdrawal_history_survive_clean_restore(
    rounded_delivery, monkeypatch, state
):
    client, db, payload, source = rounded_delivery
    accepted = e66.post_e66(client, source)
    assert accepted.status_code == 201
    original_id = accepted.get_json()["id"]
    cid = payload["community_id"]
    start, end = (
        datetime.fromisoformat(payload[key]).astimezone(ZoneInfo("Europe/Zurich"))
        for key in ("period_start", "period_end")
    )
    period = billing_runner.run_billing_period(cid, start, end, prepared_by="member")
    assert period["status"] == "created"
    issued = None
    if state == "corrected_issued":
        issued = billing_approval.approve_billing_period(
            period["period_id"], cid, approver_id="producer"
        )
        withdrawal = client.post(
            f"/admin/vnb-calculated-values/dietikon/{original_id}/withdrawals",
            headers={
                "X-Admin-Token": "synthetic-admin",
                "Idempotency-Key": "archive-withdraw",
            },
            json={"reason": "Synthetic corrected source follows"},
        )
        assert withdrawal.status_code == 201
        replacement = e66.post_e66(
            client, source.replace(b"SYNTHETIC-E66-1", b"SYNTHETIC-E66-2")
        )
        assert replacement.status_code == 201
        assert replacement.get_json()["id"] > original_id
    expected_reference = db.get_validated_calculated_values(cid, start, end)
    expected = {}
    with db.get_connection() as conn, conn.cursor() as cur:
        for table in (
            "vnb_calculated_values_deliveries",
            "vnb_calculated_values_events",
            "sdat_imports",
        ):
            cur.execute(f"SELECT * FROM {table} ORDER BY 1")
            expected[table] = [dict(row) for row in cur.fetchall()]
    for row in expected["sdat_imports"]:
        assert row["party_eics_verified"]
        # The archive does not transfer the source's local replay shortcut.
        row["party_eics_verified"] = False
    archive = community_archive.export_community_archive(cid)
    with clean_destination(db, monkeypatch):
        _configure_destination_eics(db)
        restored = community_archive.restore_community_archive(archive)
        assert restored["valid"], restored
        assert community_archive.restore_community_archive(archive)["restored"] is True
        assert db.get_validated_calculated_values(cid, start, end) == expected_reference
        with db.get_connection() as conn, conn.cursor() as cur:
            for table, rows in expected.items():
                cur.execute(f"SELECT * FROM {table} ORDER BY 1")
                assert [dict(row) for row in cur.fetchall()] == rows
        invoices = billing_approval.approve_billing_period(
            period["period_id"], cid, approver_id="producer"
        )
        if issued is not None:
            assert invoices == issued
        else:
            quantities = {
                (item["participant_id"], item["item_type"]): float(item["quantity_kwh"])
                for invoice in invoices
                for item in invoice["line_items_snapshot"]
                if item["item_type"] in {"consumer_charge", "producer_credit"}
            }
            assert quantities[("member", "consumer_charge")] == 0.333
            assert quantities[("consumer-b", "consumer_charge")] == 0.667
            assert quantities[("producer", "producer_credit")] == 1
        latest_id = expected_reference["id"]
        next_event = client.post(
            f"/admin/vnb-calculated-values/dietikon/{latest_id}/withdrawals",
            headers={
                "X-Admin-Token": "synthetic-admin",
                "Idempotency-Key": "archive-next-event",
            },
            json={"reason": "Synthetic post-migration event"},
        )
        assert next_event.status_code == 201
        assert next_event.get_json()["id"] > max(
            (row["id"] for row in expected["vnb_calculated_values_events"]), default=0
        )


def test_verified_replacement_rebuilds_a_restored_draft_with_missing_source(
    rounded_delivery, monkeypatch
):
    client, db, payload, source = rounded_delivery
    accepted = e66.post_e66(client, source)
    assert accepted.status_code == 201
    cid = payload["community_id"]
    start, end = (
        datetime.fromisoformat(payload[key]) for key in ("period_start", "period_end")
    )
    original = billing_runner.run_billing_period(cid, start, end, prepared_by="member")
    assert original["status"] == "created"

    with db.get_connection() as conn, conn.cursor() as cur:
        cur.execute("UPDATE buildings SET city_id = 'baden'")
    assert db.upsert_tenant("baden", {})
    assert db.set_sdat_sender_eics("baden", [e66.SENDER_EIC], actor="test")
    replacement = e66.post_e66(
        client,
        source.replace(b"SYNTHETIC-E66-1", b"SYNTHETIC-E66-2"),
        territory="baden",
    )
    assert replacement.status_code == 201, replacement.get_json()
    evidence = replacement.get_json()
    archive = community_archive.export_community_archive(cid)
    exported = json.loads(archive)["datasets"]["vnb_calculated_values_deliveries"]
    assert [row["id"] for row in exported] == [evidence["id"]]

    with clean_destination(db, monkeypatch):
        assert db.upsert_tenant("baden", {})
        assert db.set_sdat_sender_eics("baden", [e66.SENDER_EIC], actor="test")
        restored = community_archive.restore_community_archive(archive)
        assert restored.get("restored"), restored
        assert db.get_billing_period(original["period_id"], cid)["status"] == "draft"
        assert (
            db.get_validated_calculated_values(cid, start, end)["id"] == evidence["id"]
        )

        rebuilt = billing_runner.run_billing_period(
            cid, start, end, prepared_by="member"
        )

        assert rebuilt["status"] == "created"
        assert rebuilt["period_id"] != original["period_id"]
        retired = db.get_billing_period(original["period_id"], cid)
        assert retired["status"] == "invalidated"
        assert retired["reconciliation"]["invalidation_reason"] == "source_ineligible"
        current = db.get_billing_period(rebuilt["period_id"], cid)
        assert current["status"] == "draft"
        assert current["calculated_values_fingerprint"] == evidence["fingerprint"]


def _rehash(archive, table):
    encoded = json.dumps(
        archive["datasets"][table],
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode()
    archive["manifest"]["hashes"][table] = (
        "sha256:" + hashlib.sha256(encoded).hexdigest()
    )


@pytest.mark.parametrize(
    "fault",
    [
        "source_territory",
        "source_community",
        "source_bytes",
        "source_hash",
        "event_source",
        "event_territory",
    ],
)
def test_invalid_source_or_withdrawal_cannot_be_restored(
    configured_e66, monkeypatch, fault
):
    client, db, payload, source = configured_e66
    response = e66.post_e66(client, source)
    assert response.status_code == 201
    delivery_id = response.get_json()["id"]
    assert (
        client.post(
            f"/admin/vnb-calculated-values/dietikon/{delivery_id}/withdrawals",
            headers={
                "X-Admin-Token": "synthetic-admin",
                "Idempotency-Key": "archive-validator",
            },
            json={"reason": "Synthetic source withdrawn"},
        ).status_code
        == 201
    )
    archive = json.loads(
        community_archive.export_community_archive(payload["community_id"])
    )
    deliveries = "vnb_calculated_values_deliveries"
    events = "vnb_calculated_values_events"
    row = archive["datasets"][deliveries][0]
    event = archive["datasets"][events][0]
    if fault == "source_territory":
        row["territory"] = "baden"
    elif fault == "source_community":
        row["community_id"] = "foreign-leg"
    elif fault == "source_bytes":
        row["evidence_bytes"] = {"$binary": "Zm9yZWlnbg=="}
    elif fault == "source_hash":
        row["evidence_sha256"] = "f" * 64
    elif fault == "event_source":
        event["delivery_id"] = delivery_id + 100
    else:
        event["territory"] = "baden"
    _rehash(archive, deliveries)
    _rehash(archive, events)
    with clean_destination(db, monkeypatch):
        result = community_archive.restore_community_archive(json.dumps(archive))
        assert result["valid"] is False
        assert result["errors"]
        assert db.fetch_user_communities("member") == []
        with db.get_connection() as conn, conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) AS n FROM vnb_calculated_values_deliveries")
            assert cur.fetchone()["n"] == 0


def test_legacy_archive_import_keeps_the_original_dataset_contract(
    configured_e66, monkeypatch
):
    _, db, payload, _ = configured_e66
    archive = json.loads(
        community_archive.export_community_archive(payload["community_id"])
    )
    legacy_names = {
        "buildings",
        "communities",
        "community_members",
        "consents",
        "data_consents",
        "meter_readings",
        "community_documents",
        "leg_documents",
        "correspondence_log",
        "metering_points",
        "sdat_imports",
        "metering_point_readings",
        "sdat_veracity_flags",
        "billing_tariffs",
        "billing_periods",
        "billing_line_items",
        "invoices",
        "invoice_lifecycle_events",
        "invoice_delivery_jobs",
        "invoice_corrections",
    }
    archive["manifest"]["schema_version"] = "openleg-community-archive/1"
    archive["datasets"] = {
        name: rows for name, rows in archive["datasets"].items() if name in legacy_names
    }
    archive["manifest"]["hashes"] = {
        name: value
        for name, value in archive["manifest"]["hashes"].items()
        if name in legacy_names
    }
    with clean_destination(db, monkeypatch):
        result = community_archive.restore_community_archive(json.dumps(archive))
        assert result["valid"], result
        assert (
            db.fetch_user_communities("member")[0]["community_id"]
            == payload["community_id"]
        )


@pytest.mark.parametrize("fault", ["source_hash", "event_tenant", "ledger_identity"])
def test_corrupt_owned_evidence_cannot_be_exported(configured_e66, fault):
    client, db, payload, source = configured_e66
    accepted = e66.post_e66(client, source)
    assert accepted.status_code == 201
    delivery_id = accepted.get_json()["id"]
    with db.get_connection() as conn, conn.cursor() as cur:
        if fault == "source_hash":
            cur.execute(
                "UPDATE vnb_calculated_values_deliveries SET evidence_bytes=%s WHERE id=%s",
                (b"corrupted source", delivery_id),
            )
        elif fault == "ledger_identity":
            cur.execute(
                "UPDATE sdat_imports SET vnb_community_id='OTHER-EXTERNAL-COMMUNITY'"
            )
        else:
            cur.execute(
                """INSERT INTO vnb_calculated_values_events(territory,community_id,delivery_id,action,idempotency_key,request_fingerprint,authenticated_actor,reason)
                         VALUES ('baden',%s,%s,'withdrawn','bad-event',%s,'admin-token','PRIVATE-FOREIGN-REASON')""",
                (payload["community_id"], delivery_id, "f" * 64),
            )
    with pytest.raises(
        community_archive.ArchiveError, match="VNB evidence cannot be archived safely"
    ):
        community_archive.export_community_archive(payload["community_id"])


@pytest.mark.parametrize("foreign", ["community", "tenant", "rejected"])
def test_export_omits_unowned_or_refused_raw_source_bytes(configured_e66, foreign):
    client, db, payload, source = configured_e66
    accepted = e66.post_e66(client, source)
    assert accepted.status_code == 201
    delivery_id = accepted.get_json()["id"]
    with db.get_connection() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT * FROM vnb_calculated_values_deliveries WHERE id=%s", (delivery_id,)
        )
        row = dict(cur.fetchone())
        row.pop("id")
        row["content_fingerprint"] = "f" * 64
        row["source"] = "PRIVATE-FOREIGN-SOURCE"
        row["evidence_bytes"] = b"PRIVATE-FOREIGN-RAW-BYTES"
        row["evidence_sha256"] = hashlib.sha256(row["evidence_bytes"]).hexdigest()
        if foreign == "community":
            row["community_id"] = "foreign-community"
        elif foreign == "tenant":
            row["territory"] = "baden"
        else:
            row["status"] = "rejected"
        columns = list(row)
        values = [
            psycopg2.extras.Json(row[column])
            if isinstance(row[column], (dict, list))
            else row[column]
            for column in columns
        ]
        cur.execute(
            "INSERT INTO vnb_calculated_values_deliveries ("
            + ",".join(columns)
            + ") VALUES ("
            + ",".join(["%s"] * len(columns))
            + ")",
            values,
        )
    archive = community_archive.export_community_archive(payload["community_id"])
    assert b"PRIVATE-FOREIGN" not in archive
    held = json.loads(archive)["datasets"]["vnb_calculated_values_deliveries"]
    assert [row["id"] for row in held] == [delivery_id]


@pytest.mark.parametrize("provenance", ["evidence", "ledger", "unscoped", "overlap"])
def test_old_archive_keeps_readings_in_their_original_scope(
    configured_e66, monkeypatch, provenance
):
    client, db, payload, source = configured_e66
    assert e66.post_e66(client, source).status_code == 201
    original_leg = payload["community_id"]
    archive = json.loads(community_archive.export_community_archive(original_leg))
    datasets = archive["datasets"]
    readings_table = "metering_point_readings"
    point = datasets[readings_table][0]["metering_point_id"]
    datasets["sdat_imports"][0]["admitted_content_sha256"] = None
    for row in datasets[readings_table]:
        row.pop("source_territory", None)
        row.pop("restored_community_id", None)
    if provenance == "overlap":
        legacy = datasets[readings_table][0]
        datasets[readings_table].append(
            {
                **legacy,
                "id": legacy["id"] + 1,
                "source_document_id": "NEWER-SCOPED",
                "source_territory": "dietikon",
            }
        )
        ledger = datasets["sdat_imports"][0]
        datasets["sdat_imports"].append(
            {**ledger, "id": ledger["id"] + 1, "document_id": "NEWER-SCOPED"}
        )
    elif provenance != "ledger":
        datasets["sdat_imports"][0]["admitted_territory"] = None
    if provenance != "evidence":
        datasets["vnb_calculated_values_deliveries"].clear()
    for table in (
        readings_table,
        "sdat_imports",
        "vnb_calculated_values_deliveries",
    ):
        _rehash(archive, table)
    period = tuple(
        datetime.fromisoformat(payload[key]) for key in ("period_start", "period_end")
    )
    expected = None if provenance == "unscoped" else "dietikon"
    reading_territories = {"SYNTHETIC-E66-1": expected}
    if provenance == "overlap":
        reading_territories = {"SYNTHETIC-E66-1": None, "NEWER-SCOPED": "dietikon"}

    with clean_destination(db, monkeypatch):
        _configure_destination_eics(db)
        restored = community_archive.restore_community_archive(json.dumps(archive))
        assert restored["valid"], restored
        assert db.get_sdat_import("SYNTHETIC-E66-1")["admitted_territory"] == expected
        assert {
            row["source_document_id"]: row["source_territory"]
            for row in db.get_metering_point_readings(point)
        } == reading_territories
        assert db.get_period_readings(original_leg, *period)
        replay = community_archive.restore_community_archive(json.dumps(archive))
        assert replay["restored"]

        if provenance == "evidence":
            # An earlier restore could have populated the new schema with NULLs.
            with db.get_connection() as conn, conn.cursor() as cur:
                cur.execute("""
                    UPDATE sdat_imports SET admitted_territory = NULL;
                    UPDATE metering_point_readings SET source_territory = NULL;
                """)
        db.create_tables()
        assert db.get_sdat_import("SYNTHETIC-E66-1")["admitted_territory"] == expected
        assert {
            row["source_document_id"]: row["source_territory"]
            for row in db.get_metering_point_readings(point)
        } == reading_territories

        for territory in ("dietikon", "baden"):
            admin = territory + "-other-admin"
            assert db.save_building(
                admin,
                f"{admin}@example.invalid",
                {"address": "Testweg 1", "lat": 47.2, "lon": 8.2},
                {},
                city_id=territory,
            )
            other_leg = db.create_community_record(admin, admin, "simple", "")
            assert (
                db.upsert_metering_points(
                    [{"metering_point_id": point, "community_id": other_leg}]
                )
                == 1
            )
            expected_visible = territory == "dietikon" and expected is not None
            assert bool(db.get_period_readings(other_leg, *period)) == expected_visible


@pytest.fixture
def operator_archive(interest_database, monkeypatch, tmp_path):
    db = interest_database
    monkeypatch.setenv("SDAT_E66_RECEIVER_EIC", RECEIVER_EIC)
    assert db.upsert_tenant("dietikon", {})
    assert db.set_sdat_sender_eics("dietikon", [SENDER_EIC], actor="test")
    leg = _register_point(db, "operator-admin", "dietikon")
    assert db.upsert_metering_points(
        [{"metering_point_id": point, "community_id": leg} for point in POINTS]
    ) == len(POINTS)
    source = delivery(tmp_path)
    assert (
        sdat_import.import_paths([str(source)], compress=False).readings.new
        == FIXTURE_READINGS
    )
    return leg, community_archive.export_community_archive(leg)


@pytest.mark.parametrize("configured_sender", [None, OTHER_EIC])
def test_restore_quarantines_cli_readings_and_flags_until_parties_match(
    interest_database, monkeypatch, operator_archive, configured_sender
):
    db = interest_database
    leg, _ = operator_archive
    period = (datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 2, 1, tzinfo=UTC))
    assert db.record_sdat_veracity_flags(
        DOCUMENT_ID,
        [
            {
                "metering_point_id": POINTS[0],
                "direction": "consumption",
                "window_start": datetime(2026, 1, 5, 23, tzinfo=UTC),
                "kind": "flatline",
            }
        ],
    )
    archive = community_archive.export_community_archive(leg)
    expected_readings = db.get_period_readings(leg, *period)
    expected_flags = db.get_sdat_veracity_flags(*period)
    assert len(expected_readings) == FIXTURE_READINGS
    assert len(expected_flags) == 1
    assert len(json.loads(archive)["datasets"]["sdat_veracity_flags"]) == 1

    with clean_destination(db, monkeypatch):
        if configured_sender:
            _configure_destination_eics(db, configured_sender)
        restored = community_archive.restore_community_archive(archive)
        assert restored["restored"]
        assert db.get_period_readings(leg, *period) == []
        assert db.get_sdat_import(DOCUMENT_ID) is None
        assert db.get_sdat_veracity_flags(*period) == []
        status, reason = (
            ("eic_rejected", "sender_mismatch")
            if configured_sender
            else ("config_invalid", "sender_not_configured")
        )
        assert restored["quarantined_e66"] == [
            {"document_id": DOCUMENT_ID, "status": status, "reason": reason}
        ]

        _configure_destination_eics(db)
        restored = community_archive.restore_community_archive(archive)
        assert restored["restored"]
        assert "quarantined_e66" not in restored
        assert len(db.get_period_readings(leg, *period)) == len(expected_readings)
        assert db.get_sdat_import(DOCUMENT_ID)["row_count"] == FIXTURE_READINGS
        assert db.get_sdat_veracity_flags(*period) == expected_flags


def test_new_live_document_releases_restored_binding_after_meter_move(
    interest_database, monkeypatch, tmp_path, operator_archive
):
    db = interest_database
    original_leg, archive = operator_archive
    period = (datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 2, 1, tzinfo=UTC))
    # Simulate an older archive with only its manifest to establish the binding.
    archive = json.loads(archive)
    for row in archive["datasets"]["metering_point_readings"]:
        row.pop("operator_territory", None)
    _rehash(archive, "metering_point_readings")

    with clean_destination(db, monkeypatch):
        _configure_destination_eics(db)
        assert community_archive.restore_community_archive(json.dumps(archive))[
            "restored"
        ]
        assert len(db.get_period_readings(original_leg, *period)) == FIXTURE_READINGS
        assert db.upsert_tenant("baden", {})
        assert db.set_sdat_sender_eics("baden", [SENDER_EIC], actor="test")
        new_leg = _register_point(db, "new-admin", "baden")
        assert db.upsert_metering_points(
            [{"metering_point_id": point, "community_id": new_leg} for point in POINTS]
        ) == len(POINTS)

        # Replaying the restored document itself preserves its archived LEG binding.
        replay_source = delivery(tmp_path, "replay.xml", corrected=True)
        replay = sdat_import.import_paths(
            [str(replay_source)], force=True, compress=False
        )
        assert replay.readings.corrected == 1
        assert db.get_period_readings(new_leg, *period) == []
        assert {
            row["restored_community_id"]
            for row in db.get_metering_point_readings(POINTS[0])
        } == {original_leg}

        replacement = delivery(tmp_path, "replacement.xml", document_id="OPERATOR-NEW")
        live = sdat_import.import_paths([str(replacement)], compress=False)
        assert live.readings.corrected == 1
        assert live.readings.source_only == FIXTURE_READINGS - 1
        readings = db.get_period_readings(new_leg, *period)
        assert len(readings) == FIXTURE_READINGS
        assert {row["source_document_id"] for row in readings} == {"OPERATOR-NEW"}


def test_live_unscoped_readings_allow_same_database_restore(
    interest_database, operator_archive
):
    db = interest_database
    _, archive = operator_archive
    rows = json.loads(archive)["datasets"]["metering_point_readings"]
    assert len(rows) == FIXTURE_READINGS
    assert all(row["source_territory"] is None for row in rows)

    assert community_archive.restore_community_archive(archive, dry_run=True) == {
        "valid": True,
        "errors": [],
        "conflicts": [],
    }
    assert community_archive.restore_community_archive(archive)["restored"]
    assert all(
        row["restored_community_id"] is None
        for point in POINTS
        for row in db.get_metering_point_readings(point)
    )


@pytest.mark.parametrize("ledger_type", [None, "E31"])
def test_restore_quarantines_readings_without_an_e66_ledger(
    interest_database, monkeypatch, operator_archive, ledger_type
):
    db = interest_database
    leg, exported = operator_archive
    archive = json.loads(exported)
    ledger = archive["datasets"]["sdat_imports"]
    if ledger_type is None:
        ledger.clear()
    else:
        ledger[0]["doc_type"] = ledger_type
    _rehash(archive, "sdat_imports")
    period = (datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 2, 1, tzinfo=UTC))

    with clean_destination(db, monkeypatch):
        _configure_destination_eics(db)
        restored = community_archive.restore_community_archive(json.dumps(archive))

        assert restored["restored"]
        assert restored.get("quarantined_e66") == [
            {
                "document_id": DOCUMENT_ID,
                "status": "provenance_unverified",
                "reason": "missing_e66_ledger",
            }
        ]
        assert db.get_metering_point_reading_stats()["total_readings"] == 0
        assert db.get_period_readings(leg, *period) == []


def test_quarantine_accepts_readings_without_an_archived_id(
    interest_database, monkeypatch, operator_archive
):
    db = interest_database
    _, exported = operator_archive
    archive = json.loads(exported)
    datasets = archive["datasets"]
    datasets["sdat_imports"].clear()
    _rehash(archive, "sdat_imports")
    for row in datasets["metering_point_readings"][1:]:
        row.pop("id")
    _rehash(archive, "metering_point_readings")

    with clean_destination(db, monkeypatch):
        _configure_destination_eics(db)
        checked = community_archive.restore_community_archive(
            json.dumps(archive), dry_run=True
        )
        assert checked["valid"], checked
        restored = community_archive.restore_community_archive(json.dumps(archive))

        assert restored["restored"]
        assert [item["reason"] for item in restored["quarantined_e66"]] == [
            "missing_e66_ledger"
        ]
        assert db.get_metering_point_reading_stats()["total_readings"] == 0


@pytest.mark.parametrize("retained_with_id", [False, True])
def test_rows_without_an_archived_id_leave_archived_ids_free(
    interest_database, monkeypatch, operator_archive, retained_with_id
):
    db = interest_database
    leg, exported = operator_archive
    archive = json.loads(exported)
    readings = archive["datasets"]["metering_point_readings"]
    archived_ids = {row["id"] for row in readings}
    legacy = {
        key: value
        for key, value in readings[0].items()
        if key not in {"id", "source_document_id", "operator_territory"}
    }
    legacy["measured_at"] = "2025-06-01T00:00:00+00:00"
    readings.append(legacy)
    if retained_with_id:
        # A retained reading may hold the next ID after the quarantined ones.
        retained_id = max(archived_ids) + 1
        readings.append(
            dict(legacy, id=retained_id, measured_at="2025-06-01T00:15:00+00:00")
        )
        archived_ids.add(retained_id)
    _rehash(archive, "metering_point_readings")
    period = (datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 2, 1, tzinfo=UTC))

    with clean_destination(db, monkeypatch):
        restored = community_archive.restore_community_archive(json.dumps(archive))
        assert [item["status"] for item in restored["quarantined_e66"]] == [
            "config_invalid"
        ]
        with db.get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT id FROM metering_point_readings WHERE measured_at = %s",
                (legacy["measured_at"],),
            )
            (retained,) = cur.fetchall()
        assert retained["id"] not in archived_ids

        _configure_destination_eics(db)
        readmitted = community_archive.restore_community_archive(exported)
        assert readmitted["restored"]
        assert "quarantined_e66" not in readmitted
        assert len(db.get_period_readings(leg, *period)) == FIXTURE_READINGS


@pytest.mark.parametrize("archived_territory", ["dietikon", None])
def test_legacy_archive_readings_require_the_archived_territory(
    interest_database, monkeypatch, operator_archive, archived_territory
):
    db = interest_database
    leg, exported = operator_archive
    archive = json.loads(exported)
    datasets = archive["datasets"]
    for row in datasets["metering_point_readings"]:
        row.pop("operator_territory")
        row.pop("source_document_id")
    _rehash(archive, "metering_point_readings")
    datasets["buildings"][0]["city_id"] = archived_territory
    _rehash(archive, "buildings")
    datasets["sdat_imports"].clear()
    _rehash(archive, "sdat_imports")

    period = (datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 2, 1, tzinfo=UTC))
    with clean_destination(db, monkeypatch):
        if archived_territory:
            _configure_destination_eics(db)
        restored = community_archive.restore_community_archive(json.dumps(archive))
        assert restored["restored"]
        assert "quarantined_e66" not in restored
        assert (
            db.get_metering_point_reading_stats()["total_readings"] == FIXTURE_READINGS
        )
        assert len(db.get_period_readings(leg, *period)) == (
            FIXTURE_READINGS if archived_territory else 0
        )
        with db.get_connection() as conn, conn.cursor() as cur:
            cur.execute("UPDATE buildings SET city_id = 'baden'")
        assert db.get_period_readings(leg, *period) == []


def test_archive_cannot_supply_local_eic_verification(operator_archive):
    _, source = operator_archive
    archive = json.loads(source)
    (entry,) = archive["datasets"]["sdat_imports"]
    assert "party_eics_verified" not in entry
    entry["party_eics_verified"] = True
    _rehash(archive, "sdat_imports")

    restored = community_archive.restore_community_archive(
        json.dumps(archive), dry_run=True
    )

    assert not restored["valid"]
    assert "Unknown columns in sdat_imports" in restored["errors"]
