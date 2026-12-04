# SPDX-License-Identifier: AGPL-3.0-or-later
"""Interest retention horizons through the real PostgreSQL cleanup (#1032)."""

import uuid

import pytest

import database as db
from tests import test_interest_postgres

interest_database = test_interest_postgres.interest_database


def _register_building(building_id, *, verified=False):
    assert db.save_building(
        building_id=building_id,
        email=f"{building_id}@example.ch",
        profile={"address": "Testweg 1", "lat": 47.2, "lon": 8.2, "bfs_number": 2554},
        consents={},
        verified=verified,
        verification_token=None if verified else str(uuid.uuid4()),
    )


def _request_coverage(request_id):
    assert db.save_coverage_request(
        request_id=request_id,
        email=f"{request_id}@example.ch",
        address="Testweg 1",
        plz="4533",
        municipality_name="Riedholz",
        canton="SO",
        bfs_number=2554,
        roles=["owner"],
        has_solar=False,
        verification_token=str(uuid.uuid4()),
    )


def _age_building(cur, building_id, interval):
    cur.execute(
        "UPDATE buildings SET registered_at = NOW() - %s::interval, "
        "verification_requested_at = NOW() - %s::interval WHERE building_id = %s",
        (interval, interval, building_id),
    )


def _remaining(cur, sql):
    cur.execute(sql)
    return sorted(next(iter(row.values())) for row in cur.fetchall())


@pytest.mark.integration
def test_unconfirmed_interest_is_kept_for_365_days(interest_database):
    for name in ("kept-building", "expired-building"):
        _register_building(name)
    for name in ("kept-request", "expired-request"):
        _request_coverage(name)
    with db.get_connection() as conn, conn.cursor() as cur:
        _age_building(cur, "kept-building", "364 days")
        _age_building(cur, "expired-building", "366 days")
        cur.execute(
            "UPDATE coverage_requests SET created_at = NOW() - "
            "CASE request_id WHEN 'kept-request' THEN INTERVAL '364 days' "
            "ELSE INTERVAL '366 days' END"
        )

    assert db.cleanup_expired_interest() == {
        "coverage_requests_deleted": 1,
        "buildings_deleted": 1,
    }
    with db.get_connection() as conn, conn.cursor() as cur:
        assert _remaining(cur, "SELECT building_id FROM buildings") == ["kept-building"]
        assert _remaining(cur, "SELECT request_id FROM coverage_requests") == [
            "kept-request"
        ]


@pytest.mark.integration
def test_confirmed_interest_keeps_its_own_horizons(interest_database):
    _register_building("confirmed-building", verified=True)
    for name in ("recent-confirmation", "year-old-confirmation"):
        _request_coverage(name)
    with db.get_connection() as conn, conn.cursor() as cur:
        _age_building(cur, "confirmed-building", "400 days")
        cur.execute(
            "UPDATE coverage_requests SET verified = TRUE, "
            "created_at = NOW() - INTERVAL '400 days', verified_at = NOW() - "
            "CASE request_id WHEN 'recent-confirmation' THEN INTERVAL '11 months' "
            "ELSE INTERVAL '13 months' END"
        )

    assert db.cleanup_expired_interest() == {
        "coverage_requests_deleted": 1,
        "buildings_deleted": 0,
    }
    with db.get_connection() as conn, conn.cursor() as cur:
        assert _remaining(cur, "SELECT request_id FROM coverage_requests") == [
            "recent-confirmation"
        ]
