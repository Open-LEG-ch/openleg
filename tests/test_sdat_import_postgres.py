# SPDX-License-Identifier: AGPL-3.0-or-later
"""Admission and persistence through the scheduled and operator E66 imports."""

import gzip
import hashlib
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from threading import Event
from types import SimpleNamespace

import pytest
from psycopg2.errors import LockNotAvailable

import billing_readings
import sdat_import
import sdat_ingestion
from community_archive import PostgresArchiveStore
from scripts import import_sdat
from tests import test_interest_postgres
from tests.sdat_import_helpers import (
    DOCUMENT_ID,
    FIXTURE_READINGS,
    OTHER_EIC,
    RECEIVER_EIC,
    SENDER_EIC,
    delivery,
)

interest_database = test_interest_postgres.interest_database
pytestmark = pytest.mark.integration
POINTS = ("CH000000000000000000000000000001", "CH000000000000000000000000000002")


@pytest.fixture(autouse=True)
def configured_parties(interest_database, monkeypatch):
    db = interest_database
    monkeypatch.setenv("SDAT_E66_RECEIVER_EIC", RECEIVER_EIC)
    for territory in ("dietikon", "baden"):
        assert db.upsert_tenant(territory, {})
        assert db.set_sdat_sender_eics(territory, [SENDER_EIC], actor="test")


def _register_point(db, point, territory):
    assert db.save_building(
        point,
        f"{point}@example.invalid",
        {"address": "Testweg 1", "lat": 47.2, "lon": 8.2},
        {},
        city_id=territory,
    )
    community_id = db.create_community_record(point, point, "simple", "")
    assert community_id
    assert (
        db.upsert_metering_points(
            [{"metering_point_id": point, "community_id": community_id}]
        )
        == 1
    )
    return community_id


def _run_schedule(db, monkeypatch, tmp_path):
    assert db.upsert_tenant("dietikon", {})
    monkeypatch.setenv("SWISSELDEX_SDAT_DIR", str(tmp_path))
    directory = tmp_path / "dietikon"
    directory.mkdir(exist_ok=True)
    source = delivery(directory)
    report = sdat_ingestion.run(
        "dietikon",
        {"max_attempts": 1},
        fetcher=lambda _directory: {"downloaded": [source.name], "failed": []},
    )
    return report, source


@pytest.mark.parametrize(
    "binding", ["unknown", "unassigned", "building_only", "all_staged", "foreign"]
)
def test_scheduled_import_admits_staging_but_rejects_foreign_assignments(
    interest_database, monkeypatch, tmp_path, binding
):
    db = interest_database
    if binding == "all_staged":
        assert db.upsert_metering_points([{"metering_point_id": POINTS[0]}]) == 1
    else:
        _register_point(db, POINTS[0], "dietikon")
    if binding == "foreign":
        _register_point(db, POINTS[1], "baden")
    if binding in ("unassigned", "building_only"):
        point = {"metering_point_id": POINTS[1], "vnb_community_id": "TEST-COMMUNITY"}
        if binding == "building_only":
            point["building_id"] = POINTS[0]
        assert db.upsert_metering_points([point]) == 1

    report, source = _run_schedule(db, monkeypatch, tmp_path)

    if binding == "foreign":
        assert report["status"] == "failure"
        assert report["error"] == "territory_binding_failed"
        assert report["imported_readings"] == 0
        assert db.get_metering_point_reading_stats()["total_readings"] == 0
        assert db.get_sdat_import(DOCUMENT_ID) is None
        assert source.exists()
        with db.get_connection() as conn, conn.cursor() as cur:
            cur.execute("SELECT error_code FROM sdat_ingestion_runs")
            assert cur.fetchall() == [{"error_code": "territory_binding_failed"}]
        return

    assert report["status"] == "success"
    assert report["imported_readings"] == FIXTURE_READINGS
    assert db.get_metering_point_reading_stats()["total_readings"] == FIXTURE_READINGS
    assert db.get_metering_point_reading_stats(POINTS[1])["total_readings"] > 0
    assert db.get_metering_point(POINTS[1])["community_id"] is None
    if binding == "all_staged":
        assert db.get_metering_point(POINTS[0])["community_id"] is None
    assert db.get_sdat_import(DOCUMENT_ID)["row_count"] == FIXTURE_READINGS
    assert source.with_suffix(".xml.gz").exists()


def test_ledger_failure_rolls_back_readings_and_stubs(interest_database, tmp_path):
    db = interest_database
    source = delivery(tmp_path)
    with db.get_connection() as conn, conn.cursor() as cur:
        cur.execute("ALTER TABLE sdat_imports ADD CHECK (document_id <> 'TESTDOC-1')")

    report = sdat_import.import_paths([str(source)], territory="dietikon")

    assert not report.succeeded
    assert report.files[0].diagnostics[0].code == sdat_import.LEDGER_NOT_RECORDED
    assert report.readings.new == 0
    assert db.get_metering_point_reading_stats()["total_readings"] == 0
    assert db.get_sdat_import(DOCUMENT_ID) is None
    assert all(db.get_metering_point(point) is None for point in POINTS)
    assert source.exists()


def test_scheduled_import_accepts_same_territory_and_records_claimed_provenance(
    interest_database, monkeypatch, tmp_path
):
    db = interest_database
    for point in POINTS:
        _register_point(db, point, "dietikon")

    report, source = _run_schedule(db, monkeypatch, tmp_path)

    assert report["status"] == "success"
    assert report["imported_readings"] == FIXTURE_READINGS
    assert db.get_metering_point_reading_stats()["total_readings"] == FIXTURE_READINGS
    entry = db.get_sdat_import(DOCUMENT_ID)
    assert entry["row_count"] == FIXTURE_READINGS
    assert entry["sender_id"] == SENDER_EIC
    assert entry["receiver_id"] == RECEIVER_EIC
    assert entry["admitted_territory"] == "dietikon"
    with gzip.open(source.with_suffix(".xml.gz"), "rb") as packed:
        assert (
            entry["admitted_content_sha256"]
            == hashlib.sha256(packed.read()).hexdigest()
        )


def test_a_commented_out_known_document_id_does_not_skip_the_delivery(
    interest_database, tmp_path
):
    # #1092: the ledger already holds OLD-1, and a comment names it before the
    # real DocumentID. The delivery is still read and recorded as TESTDOC-1.
    db = interest_database
    (tmp_path / "first").mkdir()
    (tmp_path / "second").mkdir()
    earlier = delivery(tmp_path / "first", document_id="OLD-1")
    assert sdat_import.import_paths([str(earlier)], territory="dietikon").succeeded
    assert db.get_sdat_import("OLD-1") is not None
    source = delivery(tmp_path / "second", corrected=True)
    content = source.read_text(encoding="utf-8")
    source.write_text(
        content.replace(
            "<rsm:InstanceDocument>",
            "<rsm:InstanceDocument>\n      "
            "<!-- <rsm:DocumentID>OLD-1</rsm:DocumentID> -->",
            1,
        ),
        encoding="utf-8",
    )

    report = sdat_import.import_paths([str(source)], territory="dietikon")

    assert [file.status for file in report.files] == [sdat_import.IMPORTED]
    assert report.files[0].document.document_id == DOCUMENT_ID
    assert report.readings.corrected == 1
    assert db.get_sdat_import(DOCUMENT_ID)["row_count"] == FIXTURE_READINGS


@pytest.mark.parametrize("force", [False, True])
def test_operator_cli_can_mix_mapped_territories(
    interest_database, monkeypatch, tmp_path, force
):
    db = interest_database
    monkeypatch.setattr(db, "init_db", lambda: True)
    _register_point(db, POINTS[0], "dietikon")
    _register_point(db, POINTS[1], "baden")
    source = delivery(tmp_path)

    args = [str(source)]
    if force:
        assert import_sdat.main([str(source), "--no-compress"]) == 0
        delivery(tmp_path, corrected=True)
        args.append("--force")
    assert import_sdat.main(args) == 0
    assert db.get_metering_point_reading_stats()["total_readings"] == FIXTURE_READINGS
    ledger = db.get_sdat_import(DOCUMENT_ID)
    assert ledger["row_count"] == FIXTURE_READINGS
    assert ledger["corrected_count"] == int(force)


def test_scheduled_import_uses_the_leg_admin_building_territory(
    interest_database, monkeypatch, tmp_path
):
    db = interest_database
    community_id = _register_point(db, POINTS[0], "dietikon")
    _register_point(db, POINTS[1], "baden")
    assert (
        db.upsert_metering_points(
            [
                {
                    "metering_point_id": POINTS[1],
                    "community_id": community_id,
                    "building_id": POINTS[1],
                }
            ]
        )
        == 1
    )
    report, _ = _run_schedule(db, monkeypatch, tmp_path)

    assert report["status"] == "success"
    assert report["imported_readings"] == FIXTURE_READINGS
    assert db.get_metering_point_reading_stats()["total_readings"] == FIXTURE_READINGS
    assert db.get_sdat_import(DOCUMENT_ID)["row_count"] == FIXTURE_READINGS


@pytest.mark.parametrize("modified_copy", [False, True])
def test_scheduled_replay_skips_only_the_admitted_content_after_territory_change(
    interest_database, monkeypatch, tmp_path, modified_copy
):
    db = interest_database
    for point in POINTS:
        _register_point(db, point, "dietikon")
    report, source = _run_schedule(db, monkeypatch, tmp_path)
    assert report["status"] == "success"
    archive = source.with_suffix(".xml.gz")
    assert archive.exists()
    assert not source.exists()
    ledger = db.get_sdat_import(DOCUMENT_ID)

    with db.get_connection() as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE buildings SET city_id = 'baden' WHERE building_id = %s",
            (POINTS[0],),
        )

    if modified_copy:
        modified = delivery(source.parent, "modified.xml", corrected=True)
    else:

        def unexpected(*args, **kwargs):
            pytest.fail("settled archive was parsed or its bindings were locked")

        monkeypatch.setattr(sdat_import.sdat_e66, "parse_e66_xml", unexpected)
        monkeypatch.setattr(db, "get_sdat_import_binding_failures", unexpected)

    replay = sdat_ingestion.run(
        "dietikon",
        {"max_attempts": 1},
        fetcher=lambda _directory: {"downloaded": [], "failed": []},
    )

    assert replay["existing_files"] == 1
    assert replay["imported_files"] == 0
    assert replay["imported_readings"] == 0
    assert db.get_sdat_import(DOCUMENT_ID) == ledger
    if modified_copy:
        assert replay["status"] == "failure"
        assert replay["error"] == "territory_binding_failed"
        assert modified.exists()
    else:
        assert replay["status"] == "success"
        assert replay["error"] is None


def test_foreign_replay_fails_even_when_the_document_id_is_in_the_ledger(
    interest_database, monkeypatch, tmp_path
):
    db = interest_database
    for point in POINTS:
        _register_point(db, point, "baden")
    previous = tmp_path / "baden"
    previous.mkdir()
    assert sdat_import.import_paths(
        [str(delivery(previous))], territory="baden"
    ).succeeded
    ledger = db.get_sdat_import(DOCUMENT_ID)

    report, source = _run_schedule(db, monkeypatch, tmp_path)

    assert report["error"] == "territory_binding_failed"
    assert report["existing_files"] == 0
    assert report["imported_readings"] == 0
    assert db.get_sdat_import(DOCUMENT_ID) == ledger
    assert source.exists()


def test_foreign_ledger_conflict_leaves_locally_bound_delivery_unpacked(
    interest_database, monkeypatch, tmp_path
):
    db = interest_database
    previous = tmp_path / "baden"
    previous.mkdir()
    assert sdat_import.import_paths(
        [str(delivery(previous))], territory="baden"
    ).succeeded
    ledger = db.get_sdat_import(DOCUMENT_ID)
    community_id = _register_point(db, POINTS[0], "dietikon")
    assert (
        db.upsert_metering_points(
            [{"metering_point_id": POINTS[1], "community_id": community_id}]
        )
        == 1
    )

    report, source = _run_schedule(db, monkeypatch, tmp_path)

    assert report["status"] == "failure"
    assert report["error"] == "ledger_territory_conflict"
    assert report["existing_files"] == 0
    assert report["imported_readings"] == 0
    assert db.get_sdat_import(DOCUMENT_ID) == ledger
    assert source.exists()
    assert not source.with_suffix(".xml.gz").exists()
    with db.get_connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT error_code FROM sdat_ingestion_runs")
        assert cur.fetchall() == [{"error_code": "ledger_territory_conflict"}]


def test_declared_foreign_point_in_skipped_block_rejects_the_file(
    interest_database, tmp_path
):
    db = interest_database
    _register_point(db, POINTS[0], "dietikon")
    _register_point(db, POINTS[1], "baden")
    source = delivery(tmp_path)
    prefix, foreign_blocks = source.read_text().split("<!-- Point 2", 1)
    foreign_blocks = foreign_blocks.replace("<rsm:Product>", "<rsm:IgnoredProduct>")
    foreign_blocks = foreign_blocks.replace("</rsm:Product>", "</rsm:IgnoredProduct>")
    source.write_text(prefix + "<!-- Point 2" + foreign_blocks)

    result = sdat_import.import_paths([str(source)], territory="dietikon")

    assert not result.succeeded
    assert result.files[0].document.point_count == 1
    assert result.files[0].diagnostics[0].code == sdat_import.TERRITORY_BINDING_FAILED
    assert db.get_metering_point_reading_stats()["total_readings"] == 0
    assert db.get_sdat_import(DOCUMENT_ID) is None


def test_legacy_ledger_migration_preserves_the_row_and_requires_current_admission(
    interest_database, monkeypatch, tmp_path
):
    db = interest_database
    _register_point(db, POINTS[0], "baden")
    with db.get_connection() as conn, conn.cursor() as cur:
        cur.execute("""
            DROP VIEW eligible_metering_point_readings;
            ALTER TABLE sdat_imports
                DROP COLUMN sender_id, DROP COLUMN receiver_id,
                DROP COLUMN admitted_territory, DROP COLUMN admitted_content_sha256,
                DROP COLUMN party_eics_verified
        """)
        cur.execute(
            "INSERT INTO sdat_imports (document_id, row_count, file_name) VALUES (%s, %s, %s)",
            (DOCUMENT_ID, FIXTURE_READINGS, "sample.xml"),
        )
        cur.execute("SELECT * FROM sdat_imports")
        original = dict(cur.fetchone())

    db.create_tables()
    db.create_tables()

    migrated = db.get_sdat_import(DOCUMENT_ID)
    assert migrated == {
        **original,
        "sender_id": None,
        "receiver_id": None,
        "admitted_territory": None,
        "admitted_content_sha256": None,
        "party_eics_verified": False,
    }
    report, source = _run_schedule(db, monkeypatch, tmp_path)

    assert report["status"] == "failure"
    assert report["error"] == "territory_binding_failed"
    assert report["existing_files"] == 0
    assert db.get_sdat_import(DOCUMENT_ID) == migrated
    assert db.get_metering_point_reading_stats()["total_readings"] == 0
    assert db.get_metering_point(POINTS[1]) is None
    assert source.exists()


def test_scheduled_import_readmits_legacy_document_before_onboarding(
    interest_database, monkeypatch, tmp_path
):
    db = interest_database
    legacy = delivery(tmp_path)
    document, errors = sdat_import.sdat_e66.parse_e66_xml(legacy.read_text())
    assert not errors
    # Stage the old unscoped series the pre-admission importer could write.
    assert (
        db.save_metering_point_readings(document["rows"], DOCUMENT_ID)["new"]
        == FIXTURE_READINGS
    )
    assert db.record_sdat_import(document)
    # This interval shares the document ID, but is not in the scheduled file.
    with db.get_connection() as conn, conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO metering_point_readings
                (metering_point_id, direction, measured_at, total_kwh, source_document_id)
            VALUES (%s, 'consumption', '2026-01-20T00:00:00Z', 1, %s)
            """,
            (POINTS[0], DOCUMENT_ID),
        )
        cur.execute("DROP VIEW eligible_metering_point_readings")
        cur.execute("ALTER TABLE sdat_imports DROP COLUMN admitted_territory")
    db.create_tables()
    assert db.get_sdat_import(DOCUMENT_ID)["admitted_territory"] is None

    report, source = _run_schedule(db, monkeypatch, tmp_path)
    assert report["status"] == "success"

    period = (datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 2, 1, tzinfo=UTC))
    for territory in ("baden", "dietikon"):
        leg = _register_point(db, f"{territory}-admin", territory)
        assert db.upsert_metering_points(
            [{"metering_point_id": point, "community_id": leg} for point in POINTS]
        ) == len(POINTS)
        expected = FIXTURE_READINGS if territory == "dietikon" else 0
        assert len(db.get_period_readings(leg, *period)) == expected

    assert report["imported_readings"] == FIXTURE_READINGS
    assert report["existing_files"] == 0
    assert db.get_sdat_import(DOCUMENT_ID)["admitted_territory"] == "dietikon"
    assert source.with_suffix(".xml.gz").exists()
    db.create_tables()
    assert len(db.get_period_readings(leg, *period)) == FIXTURE_READINGS


def test_concurrent_imports_with_the_same_document_id_commit_only_once(
    interest_database, monkeypatch, tmp_path
):
    db = interest_database
    first = delivery(tmp_path, "first.xml")
    second = delivery(tmp_path, "second.xml")
    content = second.read_text(encoding="utf-8")
    other_points = [
        point[:-1] + suffix for point, suffix in zip(POINTS, "34", strict=True)
    ]
    for point, other in zip(POINTS, other_points, strict=True):
        content = content.replace(point, other)
    second.write_text(content, encoding="utf-8")

    # Both runs see the same preflight snapshot. Disjoint points ensure they
    # can only serialize on the document identity.
    index = db.get_sdat_import_index()
    monkeypatch.setattr(db, "get_sdat_import_index", lambda: index)

    def import_file(path):
        return sdat_import.import_paths(
            [str(path)], territory="dietikon", compress=False
        )

    with test_interest_postgres.transaction_race(monkeypatch) as race:
        writer = race.start(lambda: import_file(first), pause_before_commit=True)
        race.wait_until_staged(writer)
        waiter = race.start(lambda: import_file(second))
        race.wait_until_blocked_by(waiter, writer)
        writer.release.set()
        assert race.finish(writer).count(sdat_import.IMPORTED) == 1
        assert race.finish(waiter).count(sdat_import.ALREADY) == 1

    assert db.get_sdat_import(DOCUMENT_ID)["file_name"] == first.name
    assert db.get_metering_point_reading_stats()["total_readings"] == FIXTURE_READINGS
    assert all(db.get_metering_point(point) is None for point in other_points)


@pytest.mark.parametrize("territory", ["dietikon", "baden"])
def test_staged_readings_follow_the_assigned_leg_territory(
    interest_database, monkeypatch, tmp_path, caplog, territory
):
    db = interest_database
    report, _ = _run_schedule(db, monkeypatch, tmp_path)
    assert report["status"] == "success"

    admin = "leg-admin"
    community_id = _register_point(db, admin, territory)
    assert db.upsert_metering_points(
        [
            {
                "metering_point_id": point,
                "community_id": community_id,
                "building_id": admin,
            }
            for point in POINTS
        ]
    ) == len(POINTS)
    period = (datetime(2025, 1, 1, tzinfo=UTC), datetime(2027, 1, 1, tzinfo=UTC))
    expected = FIXTURE_READINGS if territory == "dietikon" else 0
    assert len(db.get_period_readings(community_id, *period)) == expected
    assert (
        len(db.get_billable_period_snapshot(community_id, *period)["readings"])
        == expected
    )
    assert len(db.get_building_period_readings(admin, *period)) == expected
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
    archive = PostgresArchiveStore().export_community(community_id)
    assert len(archive["metering_point_readings"]) == expected
    assert len(archive["sdat_imports"]) == bool(expected)
    assert len(archive["sdat_veracity_flags"]) == bool(expected)
    assert db.get_metering_point_reading_stats()["total_readings"] == FIXTURE_READINGS
    assert ("retained for operator review" in caplog.text) == (territory == "baden")
    assert all(point not in caplog.text for point in POINTS)

    if territory == "baden":
        forced_replay = delivery(tmp_path)
        result = sdat_import.import_paths([str(forced_replay)], force=True)
        assert (
            result.files[0].diagnostics[0].code == sdat_import.TERRITORY_BINDING_FAILED
        )
        assert db.get_period_readings(community_id, *period) == []

        replacement = delivery(tmp_path, document_id="BADEN-1")
        result = sdat_import.import_paths([str(replacement)], territory="baden")
        assert result.succeeded
        readings = db.get_period_readings(community_id, *period)
        assert {reading["source_document_id"] for reading in readings} == {"BADEN-1"}
        assert len(readings) == FIXTURE_READINGS
        assert (
            db.get_metering_point_reading_stats()["total_readings"]
            == 2 * FIXTURE_READINGS
        )


def test_registry_rejects_a_batch_with_an_unresolved_leg(interest_database, caplog):
    db = interest_database
    valid = _register_point(db, POINTS[0], "dietikon")
    unresolved = _register_point(db, POINTS[1], "dietikon")
    with db.get_connection() as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE buildings SET city_id = NULL WHERE building_id = %s", (POINTS[1],)
        )

    new_point = "CH000000000000000000000000000003"
    assert (
        db.upsert_metering_points(
            [
                {"metering_point_id": new_point, "community_id": valid},
                {"metering_point_id": POINTS[0], "community_id": unresolved},
            ]
        )
        == 0
    )
    assert db.get_metering_point(new_point) is None
    assert db.get_metering_point(POINTS[0])["community_id"] == valid
    assert unresolved in caplog.text
    assert POINTS[0] not in caplog.text


def test_unresolved_legacy_binding_blocks_import_until_bfs_backfill(
    interest_database, monkeypatch, tmp_path, caplog
):
    db = interest_database
    community_id = _register_point(db, POINTS[0], "dietikon")
    unmapped = _register_point(db, "unmapped-admin", "baden")
    assert db.upsert_tenant("dietikon", {})
    assert db.save_municipality(247, "Dietikon", subdomain="dietikon")
    with db.get_connection() as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE buildings SET city_id = NULL, bfs_number = 247 WHERE building_id = %s",
            (POINTS[0],),
        )
        cur.execute(
            "UPDATE buildings SET city_id = NULL WHERE building_id = 'unmapped-admin'"
        )

    report, source = _run_schedule(db, monkeypatch, tmp_path)
    assert report["error"] == "territory_binding_failed"
    assert report["imported_readings"] == 0
    assert db.get_sdat_import(DOCUMENT_ID) is None
    assert db.get_metering_point(POINTS[1]) is None
    assert source.exists()
    assert community_id in caplog.text
    assert f"...{POINTS[0][-6:]}" in caplog.text
    assert POINTS[0] not in caplog.text

    db.create_tables()
    db.create_tables()
    assert db.get_building(POINTS[0])["city_id"] == "dietikon"
    assert db.get_building("unmapped-admin")["city_id"] is None
    caplog.clear()
    report, _ = _run_schedule(db, monkeypatch, tmp_path)
    assert report["status"] == "success"
    assert report["imported_readings"] == FIXTURE_READINGS

    assert (
        db.upsert_metering_points(
            [{"metering_point_id": POINTS[1], "community_id": unmapped}]
        )
        == 0
    )


def test_csv_registers_first_meter_only_for_mapped_admin(
    interest_database, monkeypatch, tmp_path
):
    from scripts import import_metering_points

    db = interest_database
    assert db.upsert_tenant("dietikon", {})
    assert db.save_municipality(247, "Dietikon", subdomain="dietikon")
    for admin, bfs in (("mapped-admin", 247), ("unmapped-admin", 9999)):
        assert db.save_building(
            admin,
            f"{admin}@example.invalid",
            {"address": "Testweg 1", "lat": 47.2, "lon": 8.2, "bfs_number": bfs},
            {},
        )
    mapped = db.create_community_record("Mapped LEG", "mapped-admin", "simple", "")
    unmapped = db.create_community_record(
        "Unmapped LEG", "unmapped-admin", "simple", ""
    )
    with db.get_connection() as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE buildings SET city_id = NULL WHERE building_id IN ('mapped-admin', 'unmapped-admin')"
        )

    # Keep the test on its isolated database while invoking the actual startup DDL.
    def initialize():
        db.create_tables()
        return True

    monkeypatch.setattr(db, "init_db", initialize)
    path = tmp_path / "points.csv"
    path.write_text(f"messpunktnummer,community_id\n{POINTS[0]},{mapped}\n")
    assert import_metering_points.main([str(path)]) == 0
    assert db.get_building("mapped-admin")["city_id"] == "dietikon"
    assert db.get_metering_point(POINTS[0])["community_id"] == mapped

    path.write_text(f"messpunktnummer,community_id\n{POINTS[1]},{unmapped}\n")
    assert import_metering_points.main([str(path)]) != 0
    assert db.get_building("unmapped-admin")["city_id"] is None
    assert db.get_metering_point(POINTS[1]) is None


def test_reading_migration_backfills_scoped_provenance_and_keeps_legacy_series(
    interest_database, tmp_path
):
    db = interest_database
    community_id = _register_point(db, POINTS[0], "baden")
    assert db.upsert_metering_points([{"metering_point_id": POINTS[1]}]) == 1
    # The pre-upgrade table has a single interval key and no territory column.
    with db.get_connection() as conn, conn.cursor() as cur:
        cur.execute("""
            DROP VIEW eligible_metering_point_readings;
            ALTER TABLE metering_point_readings
                DROP CONSTRAINT mpr_interval_source_key, DROP COLUMN source_territory,
                ADD UNIQUE (metering_point_id, direction, measured_at);
            INSERT INTO sdat_imports (document_id, admitted_territory)
            VALUES ('TESTDOC-1', 'dietikon'), ('LEGACY-1', NULL);
        """)
        for point, document_id in zip(POINTS, (DOCUMENT_ID, "LEGACY-1"), strict=True):
            cur.execute(
                """
                INSERT INTO metering_point_readings
                    (metering_point_id, direction, measured_at, total_kwh, source_document_id)
                VALUES (%s, 'consumption', '2026-01-05 23:00:00+00', 0.100, %s)
                """,
                (point, document_id),
            )

    db.create_tables()
    db.create_tables()
    assert (
        db.get_metering_point_readings(POINTS[0])[0]["source_territory"] == "dietikon"
    )
    assert db.get_metering_point_readings(POINTS[1])[0]["source_territory"] is None
    assert (
        db.upsert_metering_points(
            [{"metering_point_id": POINTS[1], "community_id": community_id}]
        )
        == 1
    )
    period = (datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 2, 1, tzinfo=UTC))
    readings = db.get_period_readings(community_id, *period)
    assert readings == []  # An assignment supplies no provenance for staged history.

    # The new series and legacy series overlap. The later eligible row wins.
    current = delivery(tmp_path, "current.xml", document_id="BADEN-1")
    report = sdat_import.import_paths([str(current)], territory="baden")
    assert report.succeeded
    readings = db.get_period_readings(community_id, *period)
    assert len(readings) == FIXTURE_READINGS
    assert {reading["source_document_id"] for reading in readings} == {"BADEN-1"}


def test_reading_migration_commits_bounded_batches(interest_database, monkeypatch):
    from store import schema

    db = interest_database
    monkeypatch.setattr(schema, "_READING_PROVENANCE_BATCH_SIZE", 2)
    assert db.upsert_metering_points([{"metering_point_id": POINTS[0]}]) == 1
    with db.get_connection() as conn, conn.cursor() as cur:
        cur.execute("""
            DROP VIEW eligible_metering_point_readings;
            ALTER TABLE metering_point_readings
                DROP CONSTRAINT mpr_interval_source_key, DROP COLUMN source_territory,
                ADD UNIQUE (metering_point_id, direction, measured_at);
            INSERT INTO sdat_imports (document_id, admitted_territory)
            VALUES ('SCOPED', 'dietikon'), ('LEGACY', NULL);
        """)
        cur.execute(
            """
            INSERT INTO metering_point_readings
                (metering_point_id, direction, measured_at, source_document_id)
            SELECT %s, 'consumption', '2026-01-01'::timestamptz + i * interval '15 minutes',
                   CASE WHEN i = 3 THEN 'LEGACY' ELSE 'SCOPED' END
            FROM generate_series(1, 6) AS i;
        """,
            (POINTS[0],),
        )
        cur.execute("""
            CREATE TABLE migration_updates (transaction_id bigint, exclusive_lock boolean);
            CREATE FUNCTION track_migration_updates() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                INSERT INTO migration_updates
                SELECT txid_current(), EXISTS (
                    SELECT 1 FROM pg_locks WHERE pid = pg_backend_pid()
                      AND relation = TG_RELID AND granted AND mode = 'AccessExclusiveLock'
                );
                RETURN NEW;
            END $$;
            CREATE TRIGGER track_updates BEFORE UPDATE ON metering_point_readings
                FOR EACH ROW EXECUTE FUNCTION track_migration_updates();
        """)

    db.create_tables()

    with db.get_connection() as conn, conn.cursor() as cur:
        cur.execute("""
            SELECT count(*) AS updated, bool_or(exclusive_lock) AS exclusive_lock
            FROM migration_updates GROUP BY transaction_id ORDER BY updated
        """)
        assert cur.fetchall() == [
            {"updated": count, "exclusive_lock": False} for count in (1, 2, 2)
        ]
        cur.execute("""
            SELECT source_territory, count(*) AS readings FROM metering_point_readings
            GROUP BY source_territory ORDER BY source_territory
        """)
        assert cur.fetchall() == [
            {"source_territory": "dietikon", "readings": 5},
            {"source_territory": None, "readings": 1},
        ]


def test_reading_migration_builds_index_while_writer_holds_table_lock(
    interest_database, monkeypatch
):
    db = interest_database
    # Resume from after the nullable column was installed.
    with db.get_connection() as conn, conn.cursor() as cur:
        cur.execute("""
            DROP VIEW eligible_metering_point_readings;
            ALTER TABLE metering_point_readings
                DROP CONSTRAINT mpr_interval_source_key,
                ADD UNIQUE (metering_point_id, direction, measured_at);
        """)

    def hold_write_lock():
        with db.get_connection() as conn, conn.cursor() as cur:
            cur.execute("LOCK TABLE metering_point_readings IN ROW EXCLUSIVE MODE")

    with test_interest_postgres.transaction_race(monkeypatch) as race:
        writer = race.start(hold_write_lock, pause_before_commit=True)
        race.wait_until_staged(writer)
        migration = race.start(db.create_tables)
        race.wait_until_blocked_by(migration, writer)
        with db.get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                """
                SELECT mode, granted FROM pg_locks WHERE pid = %s
                  AND relation = 'metering_point_readings'::regclass
            """,
                (migration.pid,),
            )
            locks = cur.fetchall()
        assert locks == [{"mode": "ShareUpdateExclusiveLock", "granted": True}]
        writer.release.set()
        race.finish(writer)
        race.finish(migration)


def test_completed_metering_schema_needs_no_writer_blocking_ddl(interest_database):
    db = interest_database
    with db.get_connection() as conn, conn.cursor() as cur:
        cur.execute("""
            LOCK TABLE sdat_imports, metering_points, metering_point_readings
            IN ROW EXCLUSIVE MODE
        """)
        db.create_tables()


def test_billing_only_reports_unassigned_points_staged_in_its_territory(
    interest_database, tmp_path
):
    db = interest_database
    incoming = delivery(tmp_path)
    assert sdat_import.import_paths([str(incoming)], territory="dietikon").succeeded
    community_id = _register_point(db, POINTS[0], "baden")
    other_point = POINTS[1][:-1] + "3"
    local = delivery(tmp_path, "baden.xml", document_id="BADEN-1")
    local.write_text(local.read_text().replace(POINTS[1], other_point))
    assert sdat_import.import_paths([str(local)], territory="baden").succeeded

    period = (datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 2, 1, tzinfo=UTC))
    assert db.get_unassigned_period_metering_point_ids(community_id, *period) == [
        other_point
    ]


def test_live_operator_readings_keep_their_import_territory_on_meter_move(
    interest_database, tmp_path
):
    db = interest_database
    dietikon = _register_point(db, POINTS[0], "dietikon")
    source = delivery(tmp_path)
    assert sdat_import.import_paths(
        [str(source)], territory="dietikon", compress=False
    ).succeeded
    period = (datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 2, 1, tzinfo=UTC))
    original = db.get_period_readings(dietikon, *period)
    assert original and all(row["metering_point_id"] == POINTS[0] for row in original)

    baden = _register_point(db, "baden-admin", "baden")
    assert db.upsert_metering_points(
        [{"metering_point_id": point, "community_id": baden} for point in POINTS]
    ) == len(POINTS)
    assert db.get_period_readings(baden, *period) == []


@pytest.mark.parametrize("scoped_write", ["insert", "update", "migrated_insert"])
def test_reading_precedence_uses_write_time_in_an_older_transaction(
    interest_database, tmp_path, scoped_write
):
    db = interest_database
    leg = _register_point(db, POINTS[0], "dietikon")
    source = delivery(tmp_path)
    document, errors = sdat_import.sdat_e66.parse_e66_xml(source.read_text())
    assert not errors
    row = document["rows"][0]
    assert row["metering_point_id"] == POINTS[0]
    assert db.save_metering_point_readings([row], "OPERATOR-1")["new"] == 1
    if scoped_write == "update":
        assert (
            db.save_metering_point_readings(
                [row], "SCOPED-1", source_territory="dietikon"
            )["new"]
            == 1
        )
    elif scoped_write == "migrated_insert":
        with db.get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                "ALTER TABLE metering_point_readings ALTER COLUMN imported_at SET DEFAULT NOW()"
            )
        db.create_tables()

    with db.get_connection() as older, older.cursor() as cur:
        cur.execute(
            "SELECT 1"
        )  # Start this transaction before the operator correction.
        operator = db.save_metering_point_readings([row], "OPERATOR-2")
        assert (operator["source_only"], operator["corrected"]) == (1, 0)
        counts = db.save_metering_point_readings(
            [row], "SCOPED-2", source_territory="dietikon", connection=older
        )
        if scoped_write == "update":
            assert (counts["source_only"], counts["corrected"]) == (1, 0)
        else:
            assert counts["new"] == 1

    period = (datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 2, 1, tzinfo=UTC))
    assert [
        reading["source_document_id"]
        for reading in db.get_period_readings(leg, *period)
    ] == ["SCOPED-2"]


def test_forced_replay_refreshes_the_scoped_series(interest_database, tmp_path):
    db = interest_database
    community_id = _register_point(db, POINTS[0], "dietikon")
    first = delivery(tmp_path, "scoped.xml")
    operator = delivery(
        tmp_path, "operator.xml", document_id="OPERATOR-1", corrected=True
    )
    period = (datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 2, 1, tzinfo=UTC))

    assert sdat_import.import_paths(
        [str(first)], territory="dietikon", compress=False
    ).succeeded
    assert sdat_import.import_paths(
        [str(operator)], territory="dietikon", compress=False
    ).succeeded
    assert db.get_period_readings(community_id, *period)[0]["community_kwh"] == 0.041

    report = sdat_import.import_paths(
        [str(first)], force=True, territory="dietikon", compress=False
    )

    assert report.succeeded
    # Only the reading the operator file changed is a correction.
    assert (
        report.readings.corrected,
        report.readings.source_only,
        report.readings.unchanged,
    ) == (1, FIXTURE_READINGS - 1, 0)
    readings = db.get_period_readings(community_id, *period)
    assert readings[0]["community_kwh"] == 0.040
    assert {row["source_document_id"] for row in readings} == {DOCUMENT_ID}


def test_forced_identical_replay_reports_no_corrections(interest_database, tmp_path):
    db = interest_database
    _register_point(db, POINTS[0], "dietikon")
    first = delivery(tmp_path, "scoped.xml")
    assert sdat_import.import_paths(
        [str(first)], territory="dietikon", compress=False
    ).succeeded

    report = sdat_import.import_paths(
        [str(first)], force=True, territory="dietikon", compress=False
    )

    assert report.succeeded
    assert (
        report.readings.corrected,
        report.readings.source_only,
        report.readings.unchanged,
    ) == (0, 0, FIXTURE_READINGS)
    assert db.get_sdat_import(DOCUMENT_ID)["corrected_count"] == 0


def test_forced_replay_cannot_change_the_vnb_leg_of_a_scoped_document(
    interest_database, tmp_path
):
    db = interest_database
    cid = _register_point(db, POINTS[0], "dietikon")
    first = delivery(tmp_path)
    assert sdat_import.import_paths(
        [str(first)], territory="dietikon", compress=False
    ).succeeded
    period = (datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 2, 1, tzinfo=UTC))
    ledger = db.get_sdat_import(DOCUMENT_ID)
    readings = db.get_period_readings(cid, *period)
    assert db.get_unassigned_period_metering_point_ids(cid, *period) == [POINTS[1]]

    replay = delivery(tmp_path, "replay.xml", corrected=True)
    new_point = POINTS[0][:-1] + "3"
    replay.write_text(
        replay.read_text()
        .replace(POINTS[1], new_point)
        .replace("TEST-COMMUNITY", "CORRECTED-VNB-LEG")
    )

    report = sdat_import.import_paths([str(replay)], force=True, compress=False)

    assert report.files[0].status == sdat_import.FAILED, (
        db.get_unassigned_period_metering_point_ids(cid, *period)
    )
    assert [item.code for item in report.files[0].diagnostics] == [
        "ledger_vnb_leg_conflict"
    ]
    assert db.get_sdat_import(DOCUMENT_ID) == ledger
    assert db.get_period_readings(cid, *period) == readings
    assert db.get_metering_point_readings(new_point) == []
    assert db.get_unassigned_period_metering_point_ids(cid, *period) == [POINTS[1]]


@pytest.mark.parametrize("party", ["sender", "receiver"])
def test_forced_correction_cannot_change_verified_parties(
    interest_database, monkeypatch, tmp_path, party
):
    db = interest_database
    first = delivery(tmp_path)
    assert sdat_import.import_paths(
        [str(first)], territory="dietikon", compress=False
    ).succeeded
    ledger = db.get_sdat_import(DOCUMENT_ID)
    assert ledger["party_eics_verified"]
    readings = {point: db.get_metering_point_readings(point) for point in POINTS}
    assert all(readings.values())

    if party == "sender":
        assert db.set_sdat_sender_eics("dietikon", [OTHER_EIC], actor="test")
        previous_eic = SENDER_EIC
    else:
        monkeypatch.setenv("SDAT_E66_RECEIVER_EIC", OTHER_EIC)
        previous_eic = RECEIVER_EIC
    correction = delivery(tmp_path, "correction.xml", corrected=True)
    new_point = POINTS[0][:-1] + "3"
    correction.write_text(
        correction.read_text()
        .replace(previous_eic, OTHER_EIC)
        .replace(POINTS[1], new_point)
    )

    report = sdat_import.import_paths([str(correction)], force=True)

    assert report.files[0].status == sdat_import.FAILED
    assert [item.code for item in report.files[0].diagnostics] == [
        "ledger_party_conflict"
    ]
    assert correction.exists()
    assert db.get_sdat_import(DOCUMENT_ID) == ledger
    assert {
        point: db.get_metering_point_readings(point) for point in POINTS
    } == readings
    assert db.get_metering_point(new_point) is None


def test_startup_waits_before_metering_ddl_when_import_holds_the_ledger(
    interest_database, monkeypatch
):
    from store import schema

    db = interest_database
    with db.get_connection() as conn, conn.cursor() as cur:
        cur.execute("""
            ALTER TABLE metering_points DROP CONSTRAINT chk_metering_assignment_validity;
            ALTER TABLE sdat_imports DROP COLUMN sender_id;
        """)

    timed_out = Event()
    lock_schema = schema._lock_sdat_schema

    def observe_timeout(cur):
        try:
            lock_schema(cur)
        except LockNotAvailable:
            timed_out.set()
            raise

    monkeypatch.setattr(schema, "_SCHEMA_LOCK_TIMEOUT", "1s")
    monkeypatch.setattr(schema, "_lock_sdat_schema", observe_timeout)
    with test_interest_postgres.transaction_race(monkeypatch) as race:
        with db.get_connection() as conn, conn.cursor() as cur:
            db.lock_sdat_import(DOCUMENT_ID, POINTS, connection=conn)
            cur.execute("LOCK TABLE sdat_imports IN ROW EXCLUSIVE MODE")
            cur.execute("SELECT pg_backend_pid() AS pid")
            importer_pid = cur.fetchone()["pid"]
            startup = race.start(db.create_tables)
            race.wait_until_blocked_by(startup, SimpleNamespace(pid=importer_pid))
            with race.original_connection() as observer, observer.cursor() as check:
                check.execute(
                    """
                    SELECT relation::regclass::text AS table_name
                    FROM pg_locks WHERE pid = %s AND granted
                      AND mode = 'AccessExclusiveLock'
                      AND relation = 'metering_points'::regclass
                    """,
                    (startup.pid,),
                )
                assert check.fetchall() == []
            cur.execute("LOCK TABLE metering_points IN ROW EXCLUSIVE MODE")
            assert timed_out.wait(timeout=5), "startup did not time out and retry"
        race.finish(startup)


@pytest.mark.parametrize("reader", ["archive", "dashboard"])
def test_flags_require_a_matching_reading_after_a_meter_moves(
    interest_database, tmp_path, reader
):
    db = interest_database
    cid = _register_point(db, POINTS[0], "dietikon")
    _register_point(db, POINTS[1], "baden")
    assert sdat_import.import_paths([str(delivery(tmp_path))], compress=False).succeeded
    assert (
        db.upsert_metering_points(
            [{"metering_point_id": POINTS[1], "community_id": cid}]
        )
        == 1
    )
    period = (datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 2, 1, tzinfo=UTC))
    readings = db.get_period_readings(cid, *period)
    assert {row["metering_point_id"] for row in readings} == {POINTS[0]}
    consumption = [row for row in readings if row["direction"] == "consumption"]
    measured_at, superseded_at = (row["measured_at"] for row in consumption[:2])
    correction = {**consumption[1], "source_document_id": "LOCAL-CORRECTION"}
    assert (
        db.save_metering_point_readings([correction], source_territory="dietikon")[
            "new"
        ]
        == 1
    )
    flag = {
        "metering_point_id": POINTS[0],
        "direction": "consumption",
        "window_start": measured_at,
        "kind": "flatline",
    }
    assert db.record_sdat_veracity_flags(
        DOCUMENT_ID,
        [
            flag,
            {**flag, "metering_point_id": POINTS[1]},
            {**flag, "direction": "production"},
            {**flag, "window_start": measured_at - timedelta(minutes=15)},
            {**flag, "window_start": superseded_at},
        ],
    )
    assert db.record_sdat_veracity_flags("LOCAL-CORRECTION", [flag])

    if reader == "archive":
        flags = PostgresArchiveStore().export_community(cid)["sdat_veracity_flags"]
        assert {
            (
                row["document_id"],
                row["metering_point_id"],
                row["direction"],
                row["window_start"],
            )
            for row in flags
        } == {
            (DOCUMENT_ID, POINTS[0], "consumption", measured_at),
            (DOCUMENT_ID, POINTS[0], "consumption", superseded_at),
        }
    else:
        period_id = db.save_billing_period(
            cid,
            *period,
            {
                "total_production_kwh": 0,
                "total_allocated_kwh": 0,
                "total_network_discount_chf": 0,
                "source_document_ids": [DOCUMENT_ID, "LOCAL-CORRECTION"],
                "reconciliation": {"participant_registrations": {}},
            },
        )
        assert db.count_billing_period_veracity_flags(cid, [period_id]) == {
            period_id: 1
        }


def test_billing_ignores_unassigned_points_from_superseded_reading(
    interest_database, tmp_path
):
    db = interest_database
    cid = _register_point(db, POINTS[0], "dietikon")
    assert (
        db.upsert_metering_points(
            [
                {
                    "metering_point_id": POINTS[0],
                    "building_id": POINTS[0],
                    "expected_directions": ["consumption"],
                }
            ]
        )
        == 1
    )
    old_file = delivery(tmp_path)
    assert sdat_import.import_paths(
        [str(old_file)], territory="dietikon", compress=False
    ).succeeded
    corrected_file = delivery(
        tmp_path, "corrected.xml", document_id="SCOPED-CORRECTION"
    )
    corrected_point = POINTS[0][:-1] + "3"
    corrected_file.write_text(
        corrected_file.read_text()
        .replace(POINTS[1], corrected_point)
        .replace("TEST-COMMUNITY", "CORRECTED-VNB-LEG")
        .replace("<rsm:Volume>0.060</rsm:Volume>", "<rsm:Volume>0.100</rsm:Volume>", 1)
        .replace("<rsm:Volume>0.040</rsm:Volume>", "<rsm:Volume>0.000</rsm:Volume>", 1)
    )
    assert sdat_import.import_paths(
        [str(corrected_file)], territory="dietikon", compress=False
    ).succeeded

    # Point 2 is still staged for the old VNB LEG. Keep its operator reading
    # eligible for Dietikon so only precedence can exclude it.
    with db.get_connection() as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE metering_point_readings SET operator_territory = 'dietikon' WHERE metering_point_id = %s",
            (POINTS[1],),
        )
        cur.execute(
            "UPDATE metering_points SET active = FALSE WHERE metering_point_id = %s",
            (corrected_point,),
        )

    month = (datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 2, 1, tzinfo=UTC))
    readings = db.get_period_readings(cid, *month)
    assert readings and {row["source_document_id"] for row in readings} == {
        "SCOPED-CORRECTION"
    }
    start = readings[0]["measured_at"]
    frames = billing_readings.load_period_frames(
        cid, start, start + timedelta(minutes=15)
    )
    assert frames.provenance["source_document_ids"] == ("SCOPED-CORRECTION",)


def test_scheduled_readmission_replaces_the_ledger_vnb_leg(
    interest_database, monkeypatch, tmp_path
):
    db = interest_database
    cid = _register_point(db, POINTS[0], "dietikon")
    # Both points need a trusted territory while the original ledger stays unscoped.
    assert (
        db.upsert_metering_points(
            [{"metering_point_id": POINTS[1], "community_id": cid}]
        )
        == 1
    )
    original = delivery(tmp_path)
    assert sdat_import.import_paths([str(original)], compress=False).succeeded
    assert db.get_sdat_import(DOCUMENT_ID)["admitted_territory"] is None

    with db.get_connection() as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE metering_points SET community_id = NULL WHERE metering_point_id = %s",
            (POINTS[1],),
        )

    staged = delivery(tmp_path, "old-staged.xml", document_id="OLD-STAGED")
    staged.write_text(staged.read_text().replace(POINTS[0], POINTS[0][:-1] + "4"))
    assert sdat_import.import_paths(
        [str(staged)], territory="dietikon", compress=False
    ).succeeded

    assert {
        row["source_document_id"] for row in db.get_metering_point_readings(POINTS[1])
    } == {DOCUMENT_ID, "OLD-STAGED"}

    assert db.upsert_tenant("dietikon", {})
    monkeypatch.setenv("SWISSELDEX_SDAT_DIR", str(tmp_path))
    scheduled = tmp_path / "dietikon"
    scheduled.mkdir()
    replacement = delivery(scheduled)
    new_point = POINTS[0][:-1] + "3"
    replacement.write_text(
        replacement.read_text()
        .replace(POINTS[1], new_point)
        .replace("TEST-COMMUNITY", "CORRECTED-VNB-LEG")
    )
    digest = hashlib.sha256(replacement.read_bytes()).hexdigest()
    report = sdat_ingestion.run(
        "dietikon",
        {"max_attempts": 1},
        fetcher=lambda _directory: {"downloaded": [replacement.name], "failed": []},
    )
    assert report["status"] == "success"
    assert report["imported_files"] == 1
    ledger = db.get_sdat_import(DOCUMENT_ID)
    assert ledger["admitted_territory"] == "dietikon"
    assert ledger["admitted_content_sha256"] == digest
    period = (datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 2, 1, tzinfo=UTC))
    assert db.get_unassigned_period_metering_point_ids(cid, *period) == [new_point]
    assert ledger["vnb_community_id"] == "CORRECTED-VNB-LEG"


def test_billing_matches_only_the_latest_eligible_staged_reading(
    interest_database,
):
    db = interest_database
    assigned, staged = POINTS
    cid = _register_point(db, assigned, "dietikon")
    start = datetime(2026, 1, 6, tzinfo=UTC)
    period = (start, start + timedelta(minutes=15))
    reading = {
        "metering_point_id": staged,
        "direction": "consumption",
        "measured_at": start,
        "resolution_minutes": 15,
        "total_kwh": 1,
        "grid_kwh": 1,
        "community_kwh": 0,
    }
    assert db.record_sdat_import(
        {
            "document_id": "OLD",
            "vnb_community_id": "VNB-LEG-X",
            "admitted_territory": "dietikon",
        }
    )
    assert (
        db.save_metering_point_readings(
            [reading, {**reading, "metering_point_id": assigned}], "OLD"
        )["new"]
        == 2
    )
    assert db.get_unassigned_period_metering_point_ids(cid, *period) == [staged]

    assert db.record_sdat_import(
        {
            "document_id": "CORRECTION",
            "vnb_community_id": "VNB-LEG-Y",
            "admitted_territory": "dietikon",
        }
    )
    correction = {**reading, "total_kwh": 2, "grid_kwh": 2}
    assert (
        db.save_metering_point_readings(
            [correction], "CORRECTION", source_territory="baden"
        )["new"]
        == 1
    )
    assert db.get_unassigned_period_metering_point_ids(cid, *period) == [staged]
    assert (
        db.save_metering_point_readings(
            [correction], "CORRECTION", source_territory="dietikon"
        )["new"]
        == 1
    )
    assert db.get_unassigned_period_metering_point_ids(cid, *period) == []


@pytest.mark.parametrize("scheduled", [False, True])
@pytest.mark.parametrize(
    "case,status,reason",
    [
        ("sender", "eic_rejected", "sender_mismatch"),
        ("receiver", "eic_rejected", "receiver_mismatch"),
        ("missing_receiver", "config_invalid", "receiver_not_configured"),
        ("missing_sender", "config_invalid", "sender_not_configured"),
    ],
)
def test_e66_expected_parties_gate(
    interest_database, monkeypatch, tmp_path, scheduled, case, status, reason
):
    db = interest_database
    directory = tmp_path / "dietikon"
    directory.mkdir()
    source = delivery(directory)
    if case in ("sender", "receiver"):
        claimed = SENDER_EIC if case == "sender" else RECEIVER_EIC
        source.write_text(source.read_text().replace(claimed, OTHER_EIC))
    elif case == "missing_receiver":
        monkeypatch.setenv("SDAT_E66_RECEIVER_EIC", "")
    else:
        assert db.set_sdat_sender_eics("dietikon", [], actor="test")
    digest = hashlib.sha256(source.read_bytes()).hexdigest()

    if scheduled:
        monkeypatch.setenv("SWISSELDEX_SDAT_DIR", str(tmp_path))
        report = sdat_ingestion.run(
            "dietikon",
            {"max_attempts": 3, "retry_seconds": 0},
            fetcher=lambda _: {"downloaded": [source.name]},
        )
        assert report["error"] == status
        assert report["reason"] == reason
        assert report["attempts"] == 1
    else:
        monkeypatch.setattr(db, "init_db", lambda: True)
        assert import_sdat.main([str(source), "--territory", "dietikon"]) == 1

    assert db.get_metering_point_reading_stats()["total_readings"] == 0
    assert db.get_sdat_import(DOCUMENT_ID) is None
    assert source.exists()
    with db.get_connection() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT territory, document_id, content_sha256, status, reason FROM sdat_e66_rejections"
        )
        assert cur.fetchall() == [
            {
                "territory": "dietikon",
                "document_id": DOCUMENT_ID,
                "content_sha256": digest,
                "status": status,
                "reason": reason,
            }
        ]
        if scheduled:
            cur.execute("SELECT error_code FROM sdat_ingestion_runs")
            assert cur.fetchall() == [{"error_code": status}]


@pytest.mark.parametrize(
    "role,eic", [("sender", SENDER_EIC), ("receiver", RECEIVER_EIC)]
)
@pytest.mark.parametrize(
    "attributes",
    ["", ' schemeAgencyID="260"', ' schemeAgencyID="305" schemeID="OTHER"'],
)
def test_scheduled_import_requires_swiss_eic_scheme(
    interest_database, monkeypatch, tmp_path, role, eic, attributes
):
    db = interest_database
    monkeypatch.setenv("SWISSELDEX_SDAT_DIR", str(tmp_path))
    directory = tmp_path / "dietikon"
    directory.mkdir()
    source = delivery(directory)
    source.write_text(
        source.read_text().replace(
            f' schemeAgencyID="305">{eic}', f"{attributes}>{eic}"
        )
    )

    result = sdat_ingestion.run("dietikon", {"max_attempts": 1}, fetcher=lambda _: {})

    assert result["error"] == "eic_rejected"
    assert result["reason"] == f"{role}_mismatch"
    assert db.get_sdat_import(DOCUMENT_ID) is None
    assert db.get_metering_point_reading_stats()["total_readings"] == 0
    with db.get_connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT status, reason FROM sdat_e66_rejections")
        assert cur.fetchall() == [
            {"status": "eic_rejected", "reason": f"{role}_mismatch"}
        ]


@pytest.mark.parametrize(
    "sender_eics,status,reason",
    [
        ([OTHER_EIC], "eic_rejected", "sender_mismatch"),
        ([], "config_invalid", "sender_not_configured"),
    ],
)
def test_rotation_skips_settled_scheduled_files_but_checks_explicit_replay(
    interest_database, monkeypatch, tmp_path, sender_eics, status, reason
):
    db = interest_database
    first, source = _run_schedule(db, monkeypatch, tmp_path)
    assert first["status"] == "success"
    original = db.get_sdat_import(DOCUMENT_ID)
    assert db.set_sdat_sender_eics("dietikon", sender_eics, actor="test")
    packed = source.with_suffix(".xml.gz")
    assert packed.exists()
    schedule = {"max_attempts": 1}

    result = sdat_ingestion.run("dietikon", schedule, fetcher=lambda _: {})
    assert result["status"] == "success"
    assert result["existing_files"] == 1

    replay = sdat_import.import_paths([str(packed)], territory="dietikon")
    assert replay.files[0].diagnostics == (sdat_import.Diagnostic(status, reason),)

    new = delivery(source.parent, "new.xml", document_id="REJECTED-NEW")
    rejected = sdat_ingestion.run("dietikon", schedule, fetcher=lambda _: {})
    assert rejected["error"] == status
    assert rejected["reason"] == reason
    assert new.exists()

    result = sdat_ingestion.run("dietikon", schedule, fetcher=lambda _: {})
    assert result["status"] == "success"
    assert result["existing_files"] == 1
    assert db.get_sdat_import(DOCUMENT_ID) == original
    assert db.get_metering_point_reading_stats()["total_readings"] == FIXTURE_READINGS
    with db.get_connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT document_id FROM sdat_e66_rejections ORDER BY id")
        assert cur.fetchall() == [
            {"document_id": DOCUMENT_ID},
            {"document_id": "REJECTED-NEW"},
        ]


@pytest.mark.parametrize("missing", ["sender", "receiver"])
def test_schedule_retries_refused_file_after_party_configuration_changes(
    interest_database, monkeypatch, tmp_path, missing
):
    db = interest_database
    if missing == "sender":
        assert db.set_sdat_sender_eics("dietikon", [], actor="test")
    else:
        monkeypatch.delenv("SDAT_E66_RECEIVER_EIC")

    refused, source = _run_schedule(db, monkeypatch, tmp_path)
    assert refused["error"] == "config_invalid"
    assert refused["reason"] == f"{missing}_not_configured"
    assert db.get_sdat_import(DOCUMENT_ID) is None

    schedule = {"max_attempts": 1}
    unchanged = sdat_ingestion.run("dietikon", schedule, fetcher=lambda _: {})
    assert unchanged["status"] == "success"
    assert unchanged["imported_files"] == 0
    assert source.exists()

    if missing == "sender":
        assert db.set_sdat_sender_eics("dietikon", [SENDER_EIC], actor="test")
    else:
        monkeypatch.setenv("SDAT_E66_RECEIVER_EIC", RECEIVER_EIC)
    recovered = sdat_ingestion.run("dietikon", schedule, fetcher=lambda _: {})
    assert recovered["status"] == "success"
    assert recovered["imported_readings"] == FIXTURE_READINGS
    assert not source.exists()
    assert source.with_suffix(".xml.gz").exists()
    assert db.get_sdat_import(DOCUMENT_ID)["row_count"] == FIXTURE_READINGS


def test_party_check_refuses_territory_created_after_configuration_lock(
    interest_database,
):
    db = interest_database
    territory = "late-territory"

    class ConcurrentInsert:
        @contextmanager
        def cursor(self):
            with conn.cursor() as cur:

                class Cursor:
                    def execute(self, query, parameters):
                        cur.execute(query, parameters)
                        if "FOR SHARE" in query:
                            assert db.upsert_tenant(territory, {})
                            assert db.set_sdat_sender_eics(
                                territory, [SENDER_EIC], actor="test"
                            )

                    fetchall = cur.fetchall

                yield Cursor()

    with db.get_connection() as conn:
        result = db.check_sdat_party_eics(
            ["dietikon", territory],
            territory=territory,
            document={
                "sender_id": SENDER_EIC,
                "receiver_id": RECEIVER_EIC,
                "document_id": DOCUMENT_ID,
                "admitted_content_sha256": "a" * 64,
            },
            connection=ConcurrentInsert(),
        )

    assert result == ("config_invalid", "sender_not_configured")
    with db.get_connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT territory, status, reason FROM sdat_e66_rejections")
        assert cur.fetchall() == [
            {
                "territory": territory,
                "status": "config_invalid",
                "reason": "sender_not_configured",
            }
        ]


def test_unscoped_import_checks_each_mapped_territory(interest_database, tmp_path):
    db = interest_database
    _register_point(db, POINTS[0], "dietikon")
    _register_point(db, POINTS[1], "baden")
    assert db.set_sdat_sender_eics("baden", [OTHER_EIC], actor="test")
    source = delivery(tmp_path)

    report = sdat_import.import_paths([str(source)], force=True)

    assert report.files[0].diagnostics == (
        sdat_import.Diagnostic("eic_rejected", "sender_mismatch"),
    )
    assert db.get_metering_point_reading_stats()["total_readings"] == 0
