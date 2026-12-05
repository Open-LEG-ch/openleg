# SPDX-License-Identifier: AGPL-3.0-or-later
"""SDAT metering point persistence repository.

Holds the VNB metering point registry, the 15-minute E66 series and the
per-file import ledger. Resolves the connection seam via
``database.get_connection`` at call time so monkeypatches keep working and
``database`` can re-export these functions.

Daily E66 deliveries cover a five day window, so consecutive files overlap by
four days. Writes are therefore idempotent upserts that skip rows whose values
did not change and report how many rows were new versus corrected.
"""

import logging
from contextlib import nullcontext

from sdat_e66 import mask_point_id

logger = logging.getLogger(__name__)

_NUMERIC_FIELDS = ("total_kwh", "grid_kwh", "community_kwh")

_READING_COLUMNS = (
    "metering_point_id",
    "direction",
    "measured_at",
    "resolution_minutes",
    "total_kwh",
    "grid_kwh",
    "community_kwh",
    "condition_code",
    "source_document_id",
    "source_territory",
    "operator_territory",
)

_POINT_STUB_SQL = """
    INSERT INTO metering_points (metering_point_id) VALUES %s
    ON CONFLICT (metering_point_id) DO NOTHING
"""

# Every reading write locks its metering points until commit. same_source below
# compares against the statement snapshot, so a concurrent import of the same
# series must not commit between that snapshot and the row update. Locks are
# taken in key order to avoid deadlocks; the two-key form keeps them apart from
# the one-key advisory locks used elsewhere.
_READING_LOCK_SQL = """
    SELECT pg_advisory_xact_lock(hashtext('metering_point_readings'), key)
    FROM (
        SELECT DISTINCT hashtext(point) AS key FROM unnest(%s::text[]) AS point
    ) AS keys
    ORDER BY key
"""

# The WHERE guard does double duty: it skips rows whose values and source
# document are both unchanged, which keeps the table from churning, and it makes
# RETURNING report exactly the rows it wrote. A precedence refresh also rewrites
# unchanged rows; the caller counts those as unchanged. xmax = 0 marks a fresh
# insert; any other row is a corrected value or a source-only rewrite.
_READING_UPSERT_SQL = f"""
    INSERT INTO metering_point_readings ({", ".join(_READING_COLUMNS)})
    VALUES %s
    ON CONFLICT (metering_point_id, direction, measured_at, source_territory) DO UPDATE SET
        total_kwh = EXCLUDED.total_kwh,
        grid_kwh = EXCLUDED.grid_kwh,
        community_kwh = EXCLUDED.community_kwh,
        condition_code = EXCLUDED.condition_code,
        resolution_minutes = EXCLUDED.resolution_minutes,
        operator_territory = CASE
            WHEN metering_point_readings.source_document_id
                 IS DISTINCT FROM EXCLUDED.source_document_id
            THEN EXCLUDED.operator_territory
            ELSE metering_point_readings.operator_territory
        END,
        restored_community_id = CASE
            WHEN metering_point_readings.source_document_id
                 IS NOT DISTINCT FROM EXCLUDED.source_document_id
            THEN metering_point_readings.restored_community_id
        END,
        source_document_id = EXCLUDED.source_document_id,
        imported_at = statement_timestamp()
    WHERE {{refresh_precedence}}
       OR metering_point_readings.total_kwh
              IS DISTINCT FROM EXCLUDED.total_kwh
       OR metering_point_readings.grid_kwh
              IS DISTINCT FROM EXCLUDED.grid_kwh
       OR metering_point_readings.community_kwh
              IS DISTINCT FROM EXCLUDED.community_kwh
       OR metering_point_readings.condition_code
              IS DISTINCT FROM EXCLUDED.condition_code
       OR metering_point_readings.resolution_minutes
              IS DISTINCT FROM EXCLUDED.resolution_minutes
       OR metering_point_readings.source_document_id
              IS DISTINCT FROM EXCLUDED.source_document_id
    RETURNING metering_point_id, direction, measured_at, (xmax = 0) AS inserted,
        -- The subquery reads the statement's snapshot, so it sees the row as it
        -- was before this upsert. Matching values there mean only the source
        -- document moved (overlapping deliveries), not a corrected reading.
        -- Postgres 16 has no RETURNING OLD; _READING_LOCK_SQL keeps that
        -- snapshot current. A row it cannot see counts as a correction, the
        -- conservative side. NULL marks a correction, FALSE a source-only
        -- rewrite, and TRUE a precedence refresh that left the row as it was.
        (
            SELECT bool_or(
                previous.source_document_id
                    IS NOT DISTINCT FROM metering_point_readings.source_document_id
            )
            FROM metering_point_readings AS previous
            WHERE previous.metering_point_id
                      = metering_point_readings.metering_point_id
              AND previous.direction = metering_point_readings.direction
              AND previous.measured_at = metering_point_readings.measured_at
              AND previous.source_territory
                      IS NOT DISTINCT FROM metering_point_readings.source_territory
              AND previous.total_kwh
                      IS NOT DISTINCT FROM metering_point_readings.total_kwh
              AND previous.grid_kwh
                      IS NOT DISTINCT FROM metering_point_readings.grid_kwh
              AND previous.community_kwh
                      IS NOT DISTINCT FROM metering_point_readings.community_kwh
              AND previous.condition_code
                      IS NOT DISTINCT FROM metering_point_readings.condition_code
              AND previous.resolution_minutes
                      IS NOT DISTINCT FROM metering_point_readings.resolution_minutes
        ) AS same_source
"""

_POINT_UPSERT_SQL = """
    INSERT INTO metering_points
        (metering_point_id, vnb_community_id, community_id, building_id,
         alias, address, expected_directions)
    VALUES %s
    ON CONFLICT (metering_point_id) DO UPDATE SET
        vnb_community_id = COALESCE(
            EXCLUDED.vnb_community_id, metering_points.vnb_community_id),
        community_id = COALESCE(
            EXCLUDED.community_id, metering_points.community_id),
        building_id = COALESCE(
            EXCLUDED.building_id, metering_points.building_id),
        alias = COALESCE(EXCLUDED.alias, metering_points.alias),
        address = COALESCE(EXCLUDED.address, metering_points.address),
        expected_directions = COALESCE(
            EXCLUDED.expected_directions, metering_points.expected_directions),
        updated_at = NOW()
"""

_DIRECTION_ORDER = ("consumption", "production")

# Ein explizites REPEATABLE READ READ ONLY, bevor irgendeine Abfrage läuft:
# Punkte, Messwerte und die unzugeordnete Menge müssen denselben Stand sehen.
# READ COMMITTED würde pro Statement einen neuen Snapshot ziehen; Importe
# laufen parallel, also könnten Punkte und Messwerte auseinanderdriften.
_SNAPSHOT_TRANSACTION_SQL = "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"

_COMMUNITY_POINTS_SQL = """
    SELECT mp.metering_point_id,
           mp.building_id,
           mp.alias,
           mp.expected_directions,
           mp.vnb_community_id,
           cm.status AS member_status
    FROM metering_points mp
    LEFT JOIN community_members cm
           ON cm.community_id = mp.community_id
          AND cm.building_id = mp.building_id
    WHERE mp.community_id = %s
      AND mp.active = TRUE
    ORDER BY mp.metering_point_id
"""

# A scoped series and a legacy series can overlap. Keep the last import
# among eligible rows so an interval is only counted once.
LATEST_PERIOD_READINGS_SQL = """
    SELECT DISTINCT ON (measured_at, metering_point_id, direction)
           metering_point_id, direction, measured_at, resolution_minutes,
           total_kwh, grid_kwh, community_kwh, source_document_id
    FROM eligible_metering_point_readings mp
    WHERE {scope}
      AND measured_at >= {start}
      AND measured_at < {end}
    ORDER BY measured_at, metering_point_id, direction,
             imported_at DESC NULLS LAST, id DESC
"""
_PERIOD_READINGS_SQL = LATEST_PERIOD_READINGS_SQL.format(
    scope="mp.community_id = %s", start="%s", end="%s"
)
_BUILDING_PERIOD_READINGS_SQL = LATEST_PERIOD_READINGS_SQL.format(
    scope="mp.building_id = %s", start="%s", end="%s"
)

# The flag window ends at the timestamp of its last flagged interval.
VERACITY_FLAG_READING_MATCH_SQL = """
    r.metering_point_id = sdat_veracity_flags.metering_point_id
    AND r.source_document_id = sdat_veracity_flags.document_id
    AND r.direction = sdat_veracity_flags.direction
    AND r.measured_at BETWEEN sdat_veracity_flags.window_start
                          AND COALESCE(sdat_veracity_flags.window_end, sdat_veracity_flags.window_start)
"""

_ASSIGNED_PERIOD_READINGS_SQL = LATEST_PERIOD_READINGS_SQL.format(
    scope="mp.community_id = leg.community_id", start="%s", end="%s"
)

_UNASSIGNED_PERIOD_POINTS_SQL = f"""
    SELECT DISTINCT staged.metering_point_id
    FROM communities leg
    LEFT JOIN buildings admin ON admin.building_id = leg.admin_building_id
    CROSS JOIN LATERAL (
        SELECT DISTINCT ON (r.measured_at, r.metering_point_id, r.direction)
               r.metering_point_id, si.vnb_community_id
        FROM metering_points mp
        JOIN metering_point_readings r USING (metering_point_id)
        LEFT JOIN sdat_imports si ON si.document_id = r.source_document_id
        WHERE r.measured_at >= %s
          AND r.measured_at < %s
          AND mp.community_id IS NULL
          AND mp.active = TRUE
          AND r.restored_community_id IS NULL
          AND (
              r.source_territory = admin.city_id
              OR (r.source_territory IS NULL
                  AND si.admitted_content_sha256 IS NULL
                  AND COALESCE(si.admitted_territory, r.operator_territory) = admin.city_id
                  AND NOT EXISTS (
                      SELECT 1 FROM vnb_calculated_values_deliveries evidence
                      WHERE evidence.vnb_case_id = r.source_document_id
                        AND evidence.format_version = 'e66/1' AND evidence.status = 'accepted'
                        AND evidence.territory IS DISTINCT FROM admin.city_id
                  ))
          )
        ORDER BY r.measured_at, r.metering_point_id, r.direction,
                 r.imported_at DESC NULLS LAST, r.id DESC
    ) staged
    WHERE leg.community_id = %s
      AND staged.vnb_community_id IN (
          SELECT DISTINCT si2.vnb_community_id
          FROM ({_ASSIGNED_PERIOD_READINGS_SQL}) selected
          JOIN metering_points mp2 USING (metering_point_id)
          JOIN sdat_imports si2 ON si2.document_id = selected.source_document_id
          WHERE mp2.active = TRUE
            AND si2.vnb_community_id IS NOT NULL
      )
    ORDER BY staged.metering_point_id
"""


def _canonical_directions(value: list[str] | None) -> list[str] | None:
    """Deklarierte Richtungen in kanonischer Reihenfolge, oder None.

    None bleibt None, damit COALESCE im Upsert einen vorhandenen Wert nie
    leert. Die CSV-Aufbereitung liefert eine Liste ohne Leerzeichen.
    Duplikate und Reihenfolge der Eingabe spielen keine Rolle.
    """
    if value is None:
        return None
    if not isinstance(value, list) or not all(
        isinstance(direction, str) for direction in value
    ):
        raise TypeError("expected_directions erwartet list[str] oder None")
    if not value:
        return None
    declared = set(value)
    unknown = declared.difference(_DIRECTION_ORDER)
    if unknown:
        raise ValueError(f"Unbekannte Messrichtung(en): {', '.join(sorted(unknown))}")
    return [direction for direction in _DIRECTION_ORDER if direction in declared]


def _get_connection():
    import database

    return database.get_connection()


def _floatify(row):
    """NUMERIC kommt als Decimal zurück; pandas und numpy brauchen float."""
    result = dict(row)
    for field in _NUMERIC_FIELDS:
        if result.get(field) is not None:
            result[field] = float(result[field])
    return result


def _dedupe(rows):
    """Auf (Messpunkt, Richtung, Zeit) entdoppeln, letzter Eintrag gewinnt.

    Derselbe Konfliktschlüssel zweimal in einer INSERT-Anweisung bricht die
    ganze Anweisung ab, also die ganze Datei.
    """
    unique = {}
    for row in rows:
        key = (row["metering_point_id"], row["direction"], row["measured_at"])
        unique[key] = row
    return list(unique.values())


def _lock_point_bindings(cur, point_ids):
    # Configuration and evidence writers take these before community locks.
    for point_id in sorted(set(point_ids)):
        cur.execute(
            "SELECT pg_advisory_xact_lock(hashtext(%s))",
            (f"metering-point-binding:{point_id}",),
        )


def _sdat_point_bindings(point_ids, *, connection):
    """Resolve and lock the current LEG territory of each registered point."""
    with connection.cursor() as cur:
        cur.execute(
            """
            WITH points AS MATERIALIZED (
                SELECT metering_point_id, community_id
                FROM metering_points WHERE metering_point_id = ANY(%s)
                ORDER BY metering_point_id FOR SHARE
            ), leg_admins AS MATERIALIZED (
                SELECT community_id, admin_building_id
                FROM communities WHERE community_id IN (SELECT community_id FROM points)
                ORDER BY community_id FOR SHARE
            ), admin_buildings AS MATERIALIZED (
                SELECT building_id, city_id
                FROM buildings WHERE building_id IN (
                    SELECT admin_building_id FROM leg_admins
                )
                ORDER BY building_id FOR SHARE
            )
            SELECT p.metering_point_id, p.community_id,
                   CASE WHEN btrim(b.city_id) <> '' THEN b.city_id END AS territory
            FROM points p
            LEFT JOIN leg_admins l ON l.community_id = p.community_id
            LEFT JOIN admin_buildings b ON b.building_id = l.admin_building_id
            ORDER BY p.metering_point_id
            """,
            (point_ids,),
        )
        return cur.fetchall()


def get_sdat_import_binding_failures(point_ids, territory, *, connection):
    """Reject assigned points outside the import territory, allowing staging."""
    return [
        {**point, "unresolved": point["territory"] is None}
        for point in _sdat_point_bindings(point_ids, connection=connection)
        if point["community_id"] is not None and point["territory"] != territory
    ]


def get_sdat_point_territories(point_ids, *, connection):
    """Unscoped operator imports require a trusted territory for every point."""
    points = _sdat_point_bindings(point_ids, connection=connection)
    if len(points) != len(point_ids) or any(not point["territory"] for point in points):
        return []
    return sorted({point["territory"] for point in points})


def lock_sdat_schema(cur, *, shared=False):
    """Take the schema gate before relational locks used by an E66 import."""
    sql = (
        "SELECT pg_advisory_xact_lock_shared(hashtext('sdat-schema'))"
        if shared
        else "SELECT pg_advisory_xact_lock(hashtext('sdat-schema'))"
    )
    cur.execute(sql)


def lock_sdat_import(document_id, point_ids, *, connection):
    """Lock the schema, points, then the document before resolving LEG bindings."""
    with connection.cursor() as cur:
        lock_sdat_schema(cur, shared=True)
        _lock_point_bindings(cur, point_ids)
        cur.execute(
            "SELECT pg_advisory_xact_lock(hashtext(%s))",
            (f"sdat-document:{document_id}",),
        )
        # The lock must also work before startup adds missing ledger columns.
        cur.execute(
            "SELECT * FROM sdat_imports WHERE document_id = %s",
            (document_id,),
        )
        return cur.fetchone()


def save_metering_point_readings(
    rows,
    source_document_id=None,
    batch_size=5000,
    *,
    source_territory=None,
    refresh_precedence=False,
    connection=None,
):
    """E66 Zeilen schreiben, unveränderte überspringen.

    Returns:
        dict mit written, new, corrected, source_only, unchanged und samples.
        ``source_only`` zählt Zeilen, deren Werte gleich blieben und die nur
        das neuere Quelldokument erhielten (überlappende Lieferungen).
        ``samples`` enthält nur korrigierte Werte.
    """
    empty = {
        "written": 0,
        "new": 0,
        "corrected": 0,
        "source_only": 0,
        "unchanged": 0,
        "samples": [],
    }
    rows = _dedupe(rows)
    if not rows:
        return empty

    try:
        from psycopg2.extras import execute_values

        with (
            nullcontext(connection) if connection is not None else _get_connection()
        ) as conn:
            with conn.cursor() as cur:
                points = sorted({row["metering_point_id"] for row in rows})
                execute_values(cur, _POINT_STUB_SQL, [(point,) for point in points])
                # After the stubs: a stub insert can wait on another meter
                # registration, and holding reading locks then could deadlock.
                cur.execute(_READING_LOCK_SQL, (points,))

                operator_territories = {}
                if source_territory is None:
                    cur.execute(
                        """
                        SELECT mp.metering_point_id, admin.city_id AS territory
                        FROM metering_points mp
                        JOIN communities leg ON leg.community_id = mp.community_id
                        JOIN buildings admin ON admin.building_id = leg.admin_building_id
                        WHERE mp.metering_point_id = ANY(%s)
                          AND NULLIF(btrim(admin.city_id), '') IS NOT NULL
                        """,
                        (points,),
                    )
                    operator_territories = {
                        row["metering_point_id"]: row["territory"]
                        for row in cur.fetchall()
                    }
                values = [
                    tuple(
                        row.get(column, source_document_id)
                        if column == "source_document_id"
                        else row.get(column)
                        for column in _READING_COLUMNS[:-2]
                    )
                    + (
                        source_territory,
                        operator_territories.get(row["metering_point_id"]),
                    )
                    for row in rows
                ]
                upsert = _READING_UPSERT_SQL.format(
                    refresh_precedence="TRUE" if refresh_precedence else "FALSE"
                )
                changed = []
                for start in range(0, len(values), batch_size):
                    batch = values[start : start + batch_size]
                    returned = execute_values(
                        cur,
                        upsert,
                        batch,
                        page_size=1000,
                        fetch=True,
                    )
                    changed.extend(
                        row for row in returned or [] if row["same_source"] is not True
                    )

                new = sum(1 for row in changed if row["inserted"])
                source_only = sum(1 for row in changed if row["same_source"] is False)
                samples = [
                    (
                        row["metering_point_id"],
                        row["direction"],
                        row["measured_at"],
                    )
                    for row in changed
                    if not row["inserted"] and row["same_source"] is None
                ][:20]
                return {
                    "written": len(values),
                    "new": new,
                    "corrected": len(changed) - new - source_only,
                    "source_only": source_only,
                    "unchanged": len(values) - len(changed),
                    "samples": samples,
                }
    except Exception as e:
        if connection is not None:
            raise
        logger.error(f"[DB] Error saving metering point readings: {e}")
        return empty


def upsert_metering_points(points):
    """Register anreichern, ohne bestehende Werte zu leeren.

    ``expected_directions`` akzeptiert ``list[str] | None``. Die CSV-Aufbereitung
    übernimmt das Parsen und Entfernen von Leerzeichen.
    """
    points = [p for p in points if p.get("metering_point_id")]
    if not points:
        return 0
    try:
        from psycopg2.extras import execute_values

        with _get_connection() as conn:
            with conn.cursor() as cur:
                # Match evidence/configuration writers: point locks precede
                # community/FK locks, with a stable order for multi-point calls.
                _lock_point_bindings(cur, (str(p["metering_point_id"]) for p in points))
                values = [
                    (
                        point["metering_point_id"],
                        point.get("vnb_community_id") or None,
                        point.get("community_id") or None,
                        point.get("building_id") or None,
                        point.get("alias") or None,
                        point.get("address") or None,
                        _canonical_directions(point.get("expected_directions")),
                    )
                    for point in points
                ]
                assigned = [(point_id, leg) for point_id, _, leg, *_ in values if leg]
                if assigned and not _validate_assignment_territories(cur, assigned):
                    return 0
                execute_values(cur, _POINT_UPSERT_SQL, values)
                conflicts = (
                    _assignment_reading_conflicts(
                        cur, [point_id for point_id, _ in assigned]
                    )
                    if assigned
                    else []
                )
        for row in conflicts:
            logger.warning(
                "SDAT point %s in LEG %s has %s readings retained for operator review "
                "from territory %s",
                mask_point_id(row["metering_point_id"]),
                row["community_id"],
                row["reading_count"],
                row["source_territory"],
            )
        return len(values)
    except Exception as e:
        logger.error(f"[DB] Error upserting metering points: {e}")
        return 0


def _validate_assignment_territories(cur, assignments):
    cur.execute(
        """
        WITH legs AS MATERIALIZED (
            SELECT community_id, admin_building_id FROM communities
            WHERE community_id = ANY(%s) ORDER BY community_id FOR SHARE
        ), admins AS MATERIALIZED (
            SELECT building_id, city_id FROM buildings
            WHERE building_id IN (SELECT admin_building_id FROM legs)
            ORDER BY building_id FOR SHARE
        )
        SELECT leg.community_id
        FROM legs leg JOIN admins admin ON admin.building_id = leg.admin_building_id
        WHERE NULLIF(btrim(admin.city_id), '') IS NOT NULL
        """,
        (sorted({leg for _, leg in assignments}),),
    )
    resolved = {row["community_id"] for row in cur.fetchall()}
    unresolved = [(point, leg) for point, leg in assignments if leg not in resolved]
    for point, leg in unresolved:
        logger.warning(
            "Cannot assign SDAT point %s to LEG %s without an administrator territory",
            mask_point_id(point),
            leg,
        )
    return not unresolved


def _assignment_reading_conflicts(cur, point_ids):
    cur.execute(
        """
        SELECT r.metering_point_id, mp.community_id, r.source_territory,
               COUNT(*) AS reading_count
        FROM metering_point_readings r
        JOIN metering_points mp USING (metering_point_id)
        JOIN communities leg ON leg.community_id = mp.community_id
        JOIN buildings admin ON admin.building_id = leg.admin_building_id
        WHERE r.metering_point_id = ANY(%s)
          AND r.source_territory IS NOT NULL
          AND r.source_territory IS DISTINCT FROM admin.city_id
        GROUP BY r.metering_point_id, mp.community_id, r.source_territory
        ORDER BY r.metering_point_id, r.source_territory
        """,
        (point_ids,),
    )
    return cur.fetchall()


def get_metering_points(community_id=None, active_only=True):
    try:
        with _get_connection() as conn:
            with conn.cursor() as cur:
                query = "SELECT * FROM metering_points WHERE 1 = 1"
                params = []
                if community_id:
                    query += " AND community_id = %s"
                    params.append(community_id)
                if active_only:
                    query += " AND active = TRUE"
                query += " ORDER BY metering_point_id"
                cur.execute(query, params)
                return [dict(row) for row in cur.fetchall()]
    except Exception as e:
        logger.error(f"[DB] Error getting metering points: {e}")
        return []


def get_metering_point(metering_point_id):
    try:
        with _get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT * FROM metering_points WHERE metering_point_id = %s",
                    (metering_point_id,),
                )
                row = cur.fetchone()
                return dict(row) if row else None
    except Exception as e:
        logger.error(f"[DB] Error getting metering point: {e}")
        return None


def get_metering_point_readings(
    metering_point_id, direction=None, start=None, end=None, limit=1000
):
    try:
        with _get_connection() as conn:
            with conn.cursor() as cur:
                query = (
                    "SELECT * FROM metering_point_readings WHERE metering_point_id = %s"
                )
                params = [metering_point_id]
                if direction:
                    query += " AND direction = %s"
                    params.append(direction)
                if start:
                    query += " AND measured_at >= %s"
                    params.append(start)
                if end:
                    query += " AND measured_at <= %s"
                    params.append(end)
                query += " ORDER BY measured_at DESC LIMIT %s"
                params.append(limit)
                cur.execute(query, params)
                return [_floatify(row) for row in cur.fetchall()]
    except Exception as e:
        logger.error(f"[DB] Error getting metering point readings: {e}")
        return []


def get_community_metering_points(community_id):
    """Alle aktiven Messpunkte einer LEG mit dem Mitgliedschaftsstatus.

    LEFT JOIN, nicht INNER: ein Messpunkt ohne Mitgliedschaftszeile muss
    zurückkommen, damit die Abrechnung ihn benennen kann statt ihn stillschweigend
    zu übergehen.
    """
    try:
        with _get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(_COMMUNITY_POINTS_SQL, (community_id,))
                return [dict(row) for row in cur.fetchall()]
    except Exception as e:
        logger.error(f"[DB] Error getting community metering points: {e}")
        return []


def get_unassigned_period_metering_point_ids(community_id, period_start, period_end):
    """Aktive, nicht zugeordnete Messpunkte finden, die zu dieser LEG gehören.

    Ein Messpunkt, der noch keiner OpenLEG Community zugeordnet ist
    (community_id IS NULL), aber im abgefragten Zeitraum Messwerte aus
    SDAT Importen mit denselben öffentlichen VNB LEG Identifikatoren
    (sdat_imports.vnb_community_id) liefert wie die bereits zugeordneten
    aktiven Messpunkte dieser Community, gehört fachlich zu dieser LEG und
    muss vor der Abrechnung zugeordnet werden.

    Die VNB Identifikatoren werden aus den aktiven, dieser Community
    zugeordneten Messpunkten und deren Messwerten im halboffenen Intervall
    [period_start, period_end) abgeleitet. Messpunkte anderer VNB LEGs
    bleiben unsichtbar.

    Ein Fehler wird nicht als leeres Ergebnis verschluckt: die Abrechnung
    muss geschlossen ausfallen statt eine Periode ohne die fehlenden
    Messpunkte zu verrechnen.

    Returns:
        Sortierte Liste eindeutiger metering_point_id.
    """
    with _get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                _UNASSIGNED_PERIOD_POINTS_SQL,
                (period_start, period_end, community_id, period_start, period_end),
            )
            return [row["metering_point_id"] for row in cur.fetchall()]


def get_period_readings(community_id, period_start, period_end):
    """Messwerte einer LEG im halboffenen Intervall [period_start, period_end).

    Das Ende ist exklusiv. Ein inklusives Ende würde das Grenzintervall in zwei
    Perioden doppelt verrechnen.
    """
    try:
        with _get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    _PERIOD_READINGS_SQL,
                    (community_id, period_start, period_end),
                )
                return [_floatify(row) for row in cur.fetchall()]
    except Exception as e:
        logger.error(f"[DB] Error getting period readings: {e}")
        return []


def get_building_period_readings(building_id, period_start, period_end):
    """Messwerte aller Messpunkte eines Gebäudes im halboffenen Intervall.

    Gebäudescope statt Communityscope: ein Teilnehmer darf nur die eigenen
    Messpunkte lesen. Die NUMERIC-Kanäle kommen ungerändert als Decimal
    zurück; die Geldrechnung der Anzeige rundet selbst.

    Fehler werden nicht verschluckt: eine Anzeige, die einen Datenbankfehler
    als leere Periode verkaufen würde, müsste geschlossene Ausfälle als
    "keine Messwerte" tarnen.
    """
    with _get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                _BUILDING_PERIOD_READINGS_SQL,
                (building_id, period_start, period_end),
            )
            return [dict(row) for row in cur.fetchall()]


def get_billable_period_snapshot(community_id, period_start, period_end):
    """Alle Abrechnungsgrundlagen einer Periode in einem stabilen Snapshot.

    Die Transaktion wird vor der ersten Abfrage explizit als REPEATABLE READ
    READ ONLY gesetzt. Erst dann sehen alle vier Abfragen garantiert denselben
    Datenbankstand: die aktiven, dieser Community zugeordneten Messpunkte
    (inklusive deklarierter Richtungen und VNB Provenienz), die Messwerte im
    halboffenen Intervall [period_start, period_end) und die fachlich
    zugehörigen, aber noch nicht zugeordneten Messpunkte sowie die ursprünglichen
    Teilnehmerregistrierungen. READ COMMITTED ist
    ungültig: jedes Statement sähe einen eigenen Stand, und ein paralleler
    Import könnte die Grundlage der Rechnung mitten im Lauf verändern.

    Fehler werden nicht verschluckt: die Abrechnung muss geschlossen
    ausfallen statt auf einem leeren oder halben Bestand weiterzurechnen.

    Returns:
        dict mit points, readings, unassigned_point_ids und participant_registrations.
    """
    with _get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(_SNAPSHOT_TRANSACTION_SQL)
            cur.execute(_COMMUNITY_POINTS_SQL, (community_id,))
            points = [dict(row) for row in cur.fetchall()]
            cur.execute(_PERIOD_READINGS_SQL, (community_id, period_start, period_end))
            readings = [_floatify(row) for row in cur.fetchall()]
            cur.execute(
                _UNASSIGNED_PERIOD_POINTS_SQL,
                (period_start, period_end, community_id, period_start, period_end),
            )
            unassigned = [row["metering_point_id"] for row in cur.fetchall()]
            cur.execute(
                """SELECT building_id,referral_code FROM buildings
                   WHERE building_id=ANY(%s) ORDER BY building_id""",
                (
                    sorted(
                        {
                            point["building_id"]
                            for point in points
                            if point.get("building_id")
                        }
                    ),
                ),
            )
            registrations = {
                row["building_id"]: row["referral_code"] for row in cur.fetchall()
            }
    return {
        "points": points,
        "readings": readings,
        "unassigned_point_ids": unassigned,
        "participant_registrations": registrations,
    }


def get_metering_point_reading_stats(metering_point_id=None):
    try:
        with _get_connection() as conn:
            with conn.cursor() as cur:
                query = """
                    SELECT COUNT(*) as total_readings,
                           COUNT(DISTINCT metering_point_id) as total_points,
                           MIN(measured_at) as first_reading,
                           MAX(measured_at) as last_reading,
                           SUM(total_kwh) as total_kwh,
                           SUM(grid_kwh) as grid_kwh,
                           SUM(community_kwh) as community_kwh
                    FROM metering_point_readings
                """
                params = []
                if metering_point_id:
                    query += " WHERE metering_point_id = %s"
                    params.append(metering_point_id)
                cur.execute(query, params)
                row = cur.fetchone()
                return dict(row) if row else {}
    except Exception as e:
        logger.error(f"[DB] Error getting metering point stats: {e}")
        return {}


def record_sdat_import(document, *, connection=None):
    """Eine importierte Datei im Ledger festhalten."""
    try:
        with (
            nullcontext(connection) if connection is not None else _get_connection()
        ) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO sdat_imports (
                        document_id, doc_type, file_name, vnb_community_id,
                        document_created_at, period_start, period_end,
                        block_count, row_count, new_count, corrected_count,
                        sender_id, receiver_id, admitted_territory, admitted_content_sha256, party_eics_verified
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (document_id) DO UPDATE SET
                        file_name = EXCLUDED.file_name,
                        block_count = EXCLUDED.block_count,
                        row_count = EXCLUDED.row_count,
                        new_count = EXCLUDED.new_count,
                        corrected_count = EXCLUDED.corrected_count,
                        sender_id = CASE WHEN EXCLUDED.party_eics_verified THEN EXCLUDED.sender_id
                            ELSE COALESCE(sdat_imports.sender_id, EXCLUDED.sender_id) END,
                        receiver_id = CASE WHEN EXCLUDED.party_eics_verified THEN EXCLUDED.receiver_id
                            ELSE COALESCE(sdat_imports.receiver_id, EXCLUDED.receiver_id) END,
                        party_eics_verified = EXCLUDED.party_eics_verified,
                        vnb_community_id = CASE WHEN sdat_imports.admitted_territory IS NULL
                            AND EXCLUDED.admitted_territory IS NOT NULL
                            THEN EXCLUDED.vnb_community_id
                            ELSE sdat_imports.vnb_community_id END,
                        admitted_territory = COALESCE(EXCLUDED.admitted_territory, sdat_imports.admitted_territory),
                        admitted_content_sha256 = CASE WHEN EXCLUDED.admitted_territory IS NULL
                            THEN sdat_imports.admitted_content_sha256
                            ELSE EXCLUDED.admitted_content_sha256 END,
                        imported_at = NOW()
                """,
                    (
                        document.get("document_id"),
                        document.get("doc_type"),
                        document.get("file_name"),
                        document.get("vnb_community_id"),
                        document.get("document_created_at"),
                        document.get("period_start"),
                        document.get("period_end"),
                        document.get("block_count", 0),
                        document.get("row_count", 0),
                        document.get("new_count", 0),
                        document.get("corrected_count", 0),
                        document.get("sender_id"),
                        document.get("receiver_id"),
                        document.get("admitted_territory"),
                        document.get("admitted_content_sha256"),
                        document.get("party_eics_verified", False),
                    ),
                )
                return True
    except Exception as e:
        if connection is not None:
            raise
        logger.error(f"[DB] Error recording SDAT import: {e}")
        return False


def get_sdat_import(document_id):
    try:
        with _get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT * FROM sdat_imports WHERE document_id = %s",
                    (document_id,),
                )
                row = cur.fetchone()
                return dict(row) if row else None
    except Exception as e:
        logger.error(f"[DB] Error getting SDAT import: {e}")
        return None


def record_sdat_veracity_flags(document_id, flags):
    """Veracity-Flags einer Lieferung ersetzen die bisherigen des Dokuments.

    Ein erneuter Import derselben Datei schreibt die Flags neu, statt
    Duplikate anzuhäufen. Fehler werden verschluckt: Flags dürfen den Import
    nie blockieren.
    """
    try:
        with _get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "DELETE FROM sdat_veracity_flags WHERE document_id = %s",
                    (document_id,),
                )
                for flag in flags:
                    cur.execute(
                        """
                        INSERT INTO sdat_veracity_flags (
                            document_id, metering_point_id, direction,
                            window_start, window_end, kind, detail
                        ) VALUES (%s, %s, %s, %s, %s, %s, %s)
                    """,
                        (
                            document_id,
                            flag.get("metering_point_id"),
                            flag.get("direction"),
                            flag.get("window_start"),
                            flag.get("window_end"),
                            flag.get("kind"),
                            flag.get("detail"),
                        ),
                    )
                return True
    except Exception as e:
        logger.error(f"[DB] Error recording SDAT veracity flags: {e}")
        return False


def get_sdat_veracity_flags(period_start, period_end):
    """Flags, deren Fenster einen Abrechnungszeitraum berühren.

    Bei einem Fehler kommt eine leere Menge zurück: ein fehlender Flag darf
    die Freigabe-Ansicht nie sperren.
    """
    try:
        with _get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                """
                    SELECT document_id, metering_point_id, direction,
                           window_start, window_end, kind, detail
                    FROM sdat_veracity_flags
                    WHERE COALESCE(window_end, window_start) >= %s
                      AND window_start <= %s
                    ORDER BY window_start, metering_point_id, direction, kind
                """,
                (period_start, period_end),
            )
            return [dict(row) for row in cur.fetchall()]
    except Exception as e:
        logger.error(f"[DB] Error getting SDAT veracity flags: {e}")
        return []


def get_sdat_import_index():
    """Das Ledger als Mengen laden: ein Query statt einer Abfrage pro Datei.

    Der Import vergleicht jede Datei im Verzeichnis gegen das Ledger. Bei einem
    Archiv aus einem Jahr Lieferungen sind das hunderte Abfragen pro Lauf, für
    eine Tabelle, die komplett in den Speicher passt.

    Ein Lesefehler wird geloggt und weitergereicht, nie als leeres Ledger
    gemeldet: ein bereits importiertes älteres Dokument würde sonst erneut
    geschrieben und könnte eine spätere Korrektur überschreiben (#941).
    """
    from sdat_eic import configured_receiver_eic

    try:
        with _get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT document_id, file_name, admitted_territory, admitted_content_sha256,
                           party_eics_verified, sender_id, receiver_id, FALSE AS rejected
                    FROM sdat_imports
                    UNION ALL
                    SELECT DISTINCT NULL, NULL, territory, content_sha256,
                                    FALSE, NULL, NULL, TRUE
                    FROM sdat_e66_rejections rejection
                    WHERE territory IS NOT NULL
                      AND expected_receiver_eic = %s
                      AND sender_change_id IS NOT DISTINCT FROM (
                          SELECT id FROM sdat_e66_sender_changes
                          WHERE territory = rejection.territory
                          ORDER BY id DESC LIMIT 1
                      )
                    """,
                    (configured_receiver_eic(),),
                )
                accepted, rejected = [], set()
                for row in cur.fetchall():
                    if row.get("rejected"):
                        rejected.add(
                            (row["admitted_territory"], row["admitted_content_sha256"])
                        )
                    else:
                        accepted.append(row)
                return {
                    "document_ids": frozenset(
                        row["document_id"] for row in accepted if row["document_id"]
                    ),
                    "file_names": frozenset(
                        row["file_name"] for row in accepted if row["file_name"]
                    ),
                    "verified_admissions": {
                        (row["admitted_territory"], row["admitted_content_sha256"]): {
                            "document_id": row["document_id"],
                            "sender_id": row["sender_id"],
                            "receiver_id": row["receiver_id"],
                            "admitted_content_sha256": row["admitted_content_sha256"],
                        }
                        for row in accepted
                        if row.get("party_eics_verified")
                        and row["admitted_territory"]
                        and row["admitted_content_sha256"]
                    },
                    "rejected_files": frozenset(rejected),
                    "admitted_files": frozenset(
                        (row["admitted_territory"], row["admitted_content_sha256"])
                        for row in accepted
                        if row["admitted_territory"] and row["admitted_content_sha256"]
                    ),
                }
    except Exception as e:
        logger.error(f"[DB] Error getting SDAT import index: {e}")
        raise
