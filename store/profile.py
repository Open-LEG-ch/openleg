# SPDX-License-Identifier: AGPL-3.0-or-later
"""Gemeinde-Energieprofil-Speicher (ElCom-Tarife, Gemeindeprofile, Sonnendach).

Repository module for the municipality energy profile data domain: ElCom
tariffs, municipality profiles, and Sonnendach municipal solar data. The
connection seam is resolved via ``database.get_connection`` at call time so
existing tests that ``monkeypatch.setattr(database, "get_connection", ...)``
keep working unchanged and ``database`` can re-export these functions for
legacy callers.
"""

import json
import logging
from contextlib import contextmanager
from math import isfinite

from store.unavailable import PublicDataUnavailable

logger = logging.getLogger(__name__)


class MunicipalityProfileUnavailable(PublicDataUnavailable):
    """The municipality profile lookup could not be completed."""


def _get_connection():
    import database

    return database.get_connection()


@contextmanager
def municipality_refresh_transaction(bfs_number: int, *, bulk=False):
    """Hold a per-municipality lock until the refresh commits or rolls back."""
    with _get_connection() as conn, conn.cursor() as cur:
        if bulk:
            from store.public_data import lock_public_data_bulk

            lock_public_data_bulk(cur)
        lock_municipality_refresh(cur, bfs_number)
        yield cur


def lock_municipality_refresh(cur, bfs_number):
    cur.execute(
        "SELECT pg_advisory_xact_lock(hashtext('municipality-refresh'), %s)",
        (bfs_number,),
    )


# === ElCom Tariff Operations ===


def save_elcom_tariffs(tariffs: list[dict], *, cur=None) -> int:
    """Bulk upsert ElCom tariffs and advance the versions of affected profiles."""
    if not tariffs:
        return 0
    if cur is not None:
        return _save_elcom_tariffs(cur, tariffs)
    try:
        with _get_connection() as conn, conn.cursor() as cursor:
            return _save_elcom_tariffs(cursor, tariffs)
    except Exception as e:
        logger.error(f"[DB] Error saving ElCom tariffs: {e}")
        return 0


def _save_elcom_tariffs(cur, tariffs):
    saved, _ = _upsert_elcom_tariffs(cur, tariffs, read_back=False)
    # Readers use updated_at to key tariff context in Redis.
    cur.execute(
        """
        UPDATE municipality_profiles
        SET updated_at = GREATEST(
            clock_timestamp()::timestamp, updated_at + INTERVAL '1 microsecond'
        )
        WHERE bfs_number = ANY(%s::integer[])
        """,
        ([tariff["bfs_number"] for tariff in tariffs],),
    )
    return saved


def save_elcom_tariffs_with_readback(
    tariffs: list[dict], *, cur
) -> tuple[int, list[dict]]:
    """Write in the caller's transaction and return final values in input order."""
    return _upsert_elcom_tariffs(cur, tariffs, read_back=True)


def _upsert_elcom_tariffs(
    cur, tariffs: list[dict], *, read_back: bool
) -> tuple[int, list[dict]]:
    returning = "RETURNING id, category, grid_rp_kwh, total_rp_kwh" if read_back else ""
    persisted = {}
    for t in tariffs:
        cur.execute(
            f"""
            INSERT INTO elcom_tariffs (bfs_number, operator_name, year, category,
                total_rp_kwh, energy_rp_kwh, grid_rp_kwh, municipality_fee_rp_kwh, kev_rp_kwh)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (bfs_number, operator_name, year, category) DO UPDATE SET
                total_rp_kwh = EXCLUDED.total_rp_kwh,
                energy_rp_kwh = EXCLUDED.energy_rp_kwh,
                grid_rp_kwh = EXCLUDED.grid_rp_kwh,
                municipality_fee_rp_kwh = EXCLUDED.municipality_fee_rp_kwh,
                kev_rp_kwh = EXCLUDED.kev_rp_kwh,
                fetched_at = CURRENT_TIMESTAMP
            {returning}
        """,
            (
                t["bfs_number"],
                t.get("operator_name", ""),
                t["year"],
                t["category"],
                t.get("total_rp_kwh"),
                t.get("energy_rp_kwh"),
                t.get("grid_rp_kwh"),
                t.get("municipality_fee_rp_kwh"),
                t.get("kev_rp_kwh"),
            ),
        )
        if read_back:
            row = dict(cur.fetchone())
            # Later writes replace the values without moving the first
            # occurrence of the persisted row in ElCom's ordering.
            persisted[row["id"]] = row
    return len(tariffs), list(persisted.values())


def get_elcom_tariffs(
    bfs_number: int, year: int | None = None, *, strict: bool = False
) -> list[dict]:
    """Get ElCom tariffs for a municipality. Strict readers raise on failure."""
    try:
        with _get_connection() as conn, conn.cursor() as cur:
            if year:
                cur.execute(
                    """
                        SELECT * FROM elcom_tariffs
                        WHERE bfs_number = %s AND year = %s
                        ORDER BY category
                    """,
                    (bfs_number, year),
                )
            else:
                cur.execute(
                    """
                        SELECT * FROM elcom_tariffs
                        WHERE bfs_number = %s
                        ORDER BY year DESC, category
                    """,
                    (bfs_number,),
                )
            return [dict(row) for row in cur.fetchall()]
    except Exception as e:
        logger.error(f"[DB] Error getting ElCom tariffs: {e}")
        if strict:
            raise PublicDataUnavailable from e
        return []


def get_all_elcom_tariffs(
    *, year: int, kanton: str | None = None, strict: bool = False
) -> list[dict]:
    """Load tariffs with municipality names. Strict readers raise on failure."""
    try:
        with _get_connection() as conn, conn.cursor() as cur:
            query = """
                SELECT t.*, mp.name AS municipality_name
                FROM elcom_tariffs t
                JOIN municipality_profiles mp ON mp.bfs_number = t.bfs_number
                WHERE t.year = %s
            """
            params: list = [year]
            if kanton:
                query += " AND mp.kanton = %s"
                params.append(kanton)
            query += " ORDER BY mp.name, t.category"
            cur.execute(query, tuple(params))
            return [dict(row) for row in cur.fetchall()]
    except Exception as e:
        logger.error(f"[DB] Error getting all ElCom tariffs: {e}")
        if strict:
            raise PublicDataUnavailable from e
        return []


# === Municipality Profile Operations ===


# A valid estimate can round to CHF 0. Only the refresh that computed it can
# attest to its H4 inputs. The legacy "elcom" flag covered any category.
_INVALID_LEG_GAP = """
    municipality_profiles.leg_value_gap_chf IN ('NaN'::numeric, 'Infinity'::numeric, '-Infinity'::numeric)
    OR (
        municipality_profiles.leg_value_gap_chf = 0
        AND municipality_profiles.data_sources->'leg_value_gap_valid_h4' IS DISTINCT FROM 'true'::jsonb
    )
"""
_NORMALIZED_LEG_GAP = f"""
    CASE WHEN {_INVALID_LEG_GAP} THEN NULL ELSE municipality_profiles.leg_value_gap_chf END
"""


def _profile_from_row(row):
    profile = dict(row)
    amount = profile.get("leg_value_gap_chf")
    sources = profile.get("data_sources")
    valid_h4 = (
        isinstance(sources, dict) and sources.get("leg_value_gap_valid_h4") is True
    )
    if amount is not None and (not isfinite(amount) or (amount == 0 and not valid_h4)):
        profile["leg_value_gap_chf"] = None
    return profile


def save_municipality_profile(profile: dict, *, cur=None) -> bool:
    """Upsert a municipality profile."""
    if cur is not None:
        return _save_municipality_profile(cur, profile)
    try:
        with _get_connection() as conn, conn.cursor() as cursor:
            return _save_municipality_profile(cursor, profile)
    except Exception as e:
        logger.error(f"[DB] Error saving municipality profile: {e}")
        return False


def _save_municipality_profile(cur, profile: dict):
    cur.execute(
        f"""
        INSERT INTO municipality_profiles (bfs_number, name, kanton, population,
            solar_potential_pct, solar_installed_kwp, ev_share_pct, renewable_heating_pct,
            electricity_consumption_mwh, renewable_production_mwh,
            leg_value_gap_chf, energy_transition_score, data_sources)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
            NULLIF(NULLIF(NULLIF(%s::numeric, 'NaN'), 'Infinity'), '-Infinity'), %s, %s)
        ON CONFLICT (bfs_number) DO UPDATE SET
            name = EXCLUDED.name, kanton = EXCLUDED.kanton, population = EXCLUDED.population,
            solar_potential_pct = EXCLUDED.solar_potential_pct,
            solar_installed_kwp = EXCLUDED.solar_installed_kwp,
            ev_share_pct = EXCLUDED.ev_share_pct,
            renewable_heating_pct = EXCLUDED.renewable_heating_pct,
            electricity_consumption_mwh = EXCLUDED.electricity_consumption_mwh,
            renewable_production_mwh = EXCLUDED.renewable_production_mwh,
            leg_value_gap_chf = CASE
                WHEN EXCLUDED.data_sources->'leg_value_gap_stale' = 'true'::jsonb
                THEN {_NORMALIZED_LEG_GAP}
                ELSE EXCLUDED.leg_value_gap_chf
            END,
            energy_transition_score = EXCLUDED.energy_transition_score,
            data_sources = CASE
                WHEN EXCLUDED.data_sources->'leg_value_gap_stale' = 'true'::jsonb
                THEN (EXCLUDED.data_sources - 'leg_value_gap_valid_h4') ||
                    CASE
                        WHEN municipality_profiles.data_sources->'leg_value_gap_valid_h4' = 'true'::jsonb
                        THEN '{{"leg_value_gap_valid_h4": true}}'::jsonb
                        ELSE '{{}}'::jsonb
                    END
                ELSE EXCLUDED.data_sources
            END,
            updated_at = CURRENT_TIMESTAMP
    """,
        (
            profile["bfs_number"],
            profile["name"],
            profile.get("kanton", "ZH"),
            profile.get("population"),
            profile.get("solar_potential_pct"),
            profile.get("solar_installed_kwp"),
            profile.get("ev_share_pct"),
            profile.get("renewable_heating_pct"),
            profile.get("electricity_consumption_mwh"),
            profile.get("renewable_production_mwh"),
            profile.get("leg_value_gap_chf"),
            profile.get("energy_transition_score"),
            json.dumps(profile.get("data_sources", {})),
        ),
    )
    return True


def mark_leg_value_gap_stale(bfs_number: int, *, cur=None) -> bool:
    """Record a failed refresh for an existing profile without a full upsert."""
    if cur is not None:
        return _mark_leg_value_gap_stale(cur, bfs_number)
    try:
        with _get_connection() as conn, conn.cursor() as cursor:
            return _mark_leg_value_gap_stale(cursor, bfs_number)
    except Exception:
        logger.error("[DB] Error marking LEG value gap stale for BFS %s", bfs_number)
        return False


def _mark_leg_value_gap_stale(cur, bfs_number: int):
    cur.execute(
        f"""
        UPDATE municipality_profiles
        SET leg_value_gap_chf = {_NORMALIZED_LEG_GAP},
            data_sources = CASE
                WHEN jsonb_typeof(data_sources) = 'object' THEN data_sources
                ELSE '{{}}'::jsonb
            END || '{{"leg_value_gap_stale": true}}'::jsonb
        WHERE bfs_number = %s
          AND (data_sources->'leg_value_gap_stale' IS DISTINCT FROM 'true'::jsonb
               OR ({_INVALID_LEG_GAP}))
        """,
        (bfs_number,),
    )
    return cur.rowcount > 0


def get_municipality_profile(bfs_number: int, *, cur=None, strict=False) -> dict | None:
    """Get a profile by BFS number. Strict readers distinguish failed reads."""
    if cur is not None:
        return _get_municipality_profile(cur, bfs_number)
    try:
        with _get_connection() as conn, conn.cursor() as cursor:
            return _get_municipality_profile(cursor, bfs_number)
    except Exception as e:
        logger.error(f"[DB] Error getting municipality profile: {e}")
        if strict:
            raise MunicipalityProfileUnavailable from e
        return None


def _get_municipality_profile(cur, bfs_number: int):
    cur.execute(
        "SELECT * FROM municipality_profiles WHERE bfs_number = %s",
        (bfs_number,),
    )
    row = cur.fetchone()
    return _profile_from_row(row) if row else None


def get_all_municipality_profiles(
    kanton: str | None = None,
    order_by: str = "name",
    *,
    descending: bool = False,
    strict: bool = False,
) -> list[dict]:
    """Get all municipality profiles, optionally filtered by kanton.

    Strict readers raise PublicDataUnavailable instead of returning [].
    """
    # Build ORDER BY from fixed SQL expressions and direction keywords.
    order_columns = {
        "name": "name",
        "population": "population",
        "energy_transition_score": "energy_transition_score",
        "leg_value_gap_chf": _NORMALIZED_LEG_GAP,
        "pv_score_pct": "pv_score_pct",
        "bfs_number": "bfs_number",
    }
    order_column = order_columns.get(order_by, "name")
    direction = "DESC" if descending else "ASC"
    order_clause = f"{order_column} {direction}"
    if order_by == "leg_value_gap_chf":
        order_clause += " NULLS LAST, bfs_number"
    try:
        with _get_connection() as conn, conn.cursor() as cur:
            if kanton:
                cur.execute(
                    f"""
                        SELECT * FROM municipality_profiles
                        WHERE kanton = %s ORDER BY {order_clause}
                    """,
                    (kanton,),
                )
            else:
                cur.execute(
                    f"SELECT * FROM municipality_profiles ORDER BY {order_clause}"
                )
            return [_profile_from_row(row) for row in cur.fetchall()]
    except Exception as e:
        logger.error(f"[DB] Error getting municipality profiles: {e}")
        if strict:
            raise PublicDataUnavailable from e
        return []


def search_municipality_profiles(q: str, limit: int = 10) -> list[dict]:
    """Search municipality profiles by name (case-insensitive substring)."""
    q = (q or "").strip()
    if not q:
        return []
    try:
        with _get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                """
                    SELECT * FROM municipality_profiles
                    WHERE name ILIKE %s
                    ORDER BY name
                    LIMIT %s
                """,
                (f"%{q}%", max(1, min(int(limit), 50))),
            )
            return [_profile_from_row(row) for row in cur.fetchall()]
    except Exception as e:
        logger.error(f"[DB] Error searching municipality profiles: {e}")
        return []


def get_all_municipality_profile_bfs_numbers() -> list[int]:
    """Get sorted BFS numbers from municipality_profiles."""
    try:
        with _get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT bfs_number FROM municipality_profiles ORDER BY bfs_number"
            )
            return [int(row["bfs_number"]) for row in cur.fetchall()]
    except Exception as e:
        logger.error(f"[DB] Error getting municipality profile BFS list: {e}")
        return []


def get_profile_bfs_missing_elcom_tariffs(year: int, limit: int = 50) -> list[int]:
    """Get BFS numbers with a profile but without elcom_tariffs rows for the target year."""
    safe_limit = max(1, min(int(limit), 500))
    try:
        with _get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                """
                    SELECT p.bfs_number
                    FROM municipality_profiles p
                    LEFT JOIN elcom_tariffs t
                      ON t.bfs_number = p.bfs_number AND t.year = %s
                    WHERE t.bfs_number IS NULL
                    ORDER BY p.bfs_number
                    LIMIT %s
                    """,
                (int(year), safe_limit),
            )
            return [int(row["bfs_number"]) for row in cur.fetchall()]
    except Exception as e:
        logger.error(f"[DB] Error getting missing ElCom BFS list: {e}")
        return []


# === Sonnendach Municipal Operations ===


def save_sonnendach_municipal(data: dict, *, cur=None) -> bool:
    """Upsert sonnendach municipal solar data."""
    if cur is not None:
        return _save_sonnendach_municipal(cur, data)
    try:
        with _get_connection() as conn, conn.cursor() as cursor:
            return _save_sonnendach_municipal(cursor, data)
    except Exception as e:
        logger.error(f"[DB] Error saving sonnendach data: {e}")
        return False


def _save_sonnendach_municipal(cur, data):
    cur.execute(
        """
        INSERT INTO sonnendach_municipal (bfs_number, total_roof_area_m2, suitable_roof_area_m2,
            potential_kwh_year, potential_kwp, utilization_pct)
        VALUES (%s, %s, %s, %s, %s, %s)
        ON CONFLICT (bfs_number) DO UPDATE SET
            total_roof_area_m2 = EXCLUDED.total_roof_area_m2,
            suitable_roof_area_m2 = EXCLUDED.suitable_roof_area_m2,
            potential_kwh_year = EXCLUDED.potential_kwh_year,
            potential_kwp = EXCLUDED.potential_kwp,
            utilization_pct = EXCLUDED.utilization_pct,
            fetched_at = CURRENT_TIMESTAMP
    """,
        (
            data["bfs_number"],
            data.get("total_roof_area_m2"),
            data.get("suitable_roof_area_m2"),
            data.get("potential_kwh_year"),
            data.get("potential_kwp"),
            data.get("utilization_pct"),
        ),
    )
    return True


def get_sonnendach_municipal(bfs_number: int, *, strict: bool = False) -> dict | None:
    """Get sonnendach data for a municipality. Strict readers raise on failure."""
    try:
        with _get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT * FROM sonnendach_municipal WHERE bfs_number = %s",
                (bfs_number,),
            )
            row = cur.fetchone()
            return dict(row) if row else None
    except Exception as e:
        logger.error(f"[DB] Error getting sonnendach data: {e}")
        if strict:
            raise PublicDataUnavailable from e
        return None
