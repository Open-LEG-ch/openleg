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
)

_POINT_STUB_SQL = """
    INSERT INTO metering_points (metering_point_id) VALUES %s
    ON CONFLICT (metering_point_id) DO NOTHING
"""

# Every reading write locks its metering points until commit. source_only below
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
# RETURNING report exactly the rows it wrote. xmax = 0 marks a fresh insert;
# any other returned row is either a corrected value or a source-only rewrite.
_READING_UPSERT_SQL = f"""
    INSERT INTO metering_point_readings ({", ".join(_READING_COLUMNS)})
    VALUES %s
    ON CONFLICT (metering_point_id, direction, measured_at) DO UPDATE SET
        total_kwh = EXCLUDED.total_kwh,
        grid_kwh = EXCLUDED.grid_kwh,
        community_kwh = EXCLUDED.community_kwh,
        condition_code = EXCLUDED.condition_code,
        resolution_minutes = EXCLUDED.resolution_minutes,
        source_document_id = EXCLUDED.source_document_id,
        imported_at = NOW()
    WHERE metering_point_readings.total_kwh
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
        -- conservative side.
        EXISTS (
            SELECT 1 FROM metering_point_readings AS previous
            WHERE previous.metering_point_id
                      = metering_point_readings.metering_point_id
              AND previous.direction = metering_point_readings.direction
              AND previous.measured_at = metering_point_readings.measured_at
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
        ) AS source_only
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

_PERIOD_READINGS_SQL = """
    SELECT r.metering_point_id,
           r.direction,
           r.measured_at,
           r.resolution_minutes,
           r.total_kwh,
           r.grid_kwh,
           r.community_kwh,
           r.source_document_id
    FROM metering_point_readings r
    JOIN metering_points mp
      ON mp.metering_point_id = r.metering_point_id
    WHERE mp.community_id = %s
      AND r.measured_at >= %s
      AND r.measured_at < %s
    ORDER BY r.measured_at, r.metering_point_id, r.direction
"""

_BUILDING_PERIOD_READINGS_SQL = """
    SELECT r.metering_point_id,
           r.direction,
           r.measured_at,
           r.resolution_minutes,
           r.total_kwh,
           r.grid_kwh,
           r.community_kwh,
           r.source_document_id
    FROM metering_point_readings r
    JOIN metering_points mp
      ON mp.metering_point_id = r.metering_point_id
    WHERE mp.building_id = %s
      AND r.measured_at >= %s
      AND r.measured_at < %s
    ORDER BY r.measured_at, r.metering_point_id, r.direction
"""

_UNASSIGNED_PERIOD_POINTS_SQL = """
    SELECT DISTINCT mp.metering_point_id
    FROM metering_points mp
    JOIN metering_point_readings r
      ON r.metering_point_id = mp.metering_point_id
     AND r.measured_at >= %s
     AND r.measured_at < %s
    JOIN sdat_imports si
      ON si.document_id = r.source_document_id
    WHERE mp.community_id IS NULL
      AND mp.active = TRUE
      AND si.vnb_community_id IN (
          SELECT DISTINCT si2.vnb_community_id
          FROM metering_points mp2
          JOIN metering_point_readings r2
            ON r2.metering_point_id = mp2.metering_point_id
           AND r2.measured_at >= %s
           AND r2.measured_at < %s
          JOIN sdat_imports si2
            ON si2.document_id = r2.source_document_id
          WHERE mp2.community_id = %s
            AND mp2.active = TRUE
            AND si2.vnb_community_id IS NOT NULL
      )
    ORDER BY mp.metering_point_id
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


def save_metering_point_readings(
    rows, source_document_id=None, batch_size=5000, *, connection=None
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

                values = [
                    tuple(
                        row.get(column)
                        if column != "source_document_id"
                        else row.get(column, source_document_id)
                        for column in _READING_COLUMNS
                    )
                    for row in rows
                ]
                changed = []
                for start in range(0, len(values), batch_size):
                    batch = values[start : start + batch_size]
                    returned = execute_values(
                        cur,
                        _READING_UPSERT_SQL,
                        batch,
                        page_size=1000,
                        fetch=True,
                    )
                    changed.extend(returned or [])

                new = sum(1 for row in changed if row["inserted"])
                source_only = sum(
                    1 for row in changed if not row["inserted"] and row["source_only"]
                )
                samples = [
                    (
                        row["metering_point_id"],
                        row["direction"],
                        row["measured_at"],
                    )
                    for row in changed
                    if not row["inserted"] and not row["source_only"]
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
                for point_id in sorted({str(p["metering_point_id"]) for p in points}):
                    cur.execute(
                        "SELECT pg_advisory_xact_lock(hashtext(%s))",
                        (f"metering-point-binding:{point_id}",),
                    )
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
                execute_values(cur, _POINT_UPSERT_SQL, values)
                return len(values)
    except Exception as e:
        logger.error(f"[DB] Error upserting metering points: {e}")
        return 0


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
                (period_start, period_end, period_start, period_end, community_id),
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
                (period_start, period_end, period_start, period_end, community_id),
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
                        block_count, row_count, new_count, corrected_count
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (document_id) DO UPDATE SET
                        file_name = EXCLUDED.file_name,
                        block_count = EXCLUDED.block_count,
                        row_count = EXCLUDED.row_count,
                        new_count = EXCLUDED.new_count,
                        corrected_count = EXCLUDED.corrected_count,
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
    try:
        with _get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT document_id, file_name FROM sdat_imports")
                rows = cur.fetchall()
                return {
                    "document_ids": frozenset(
                        row["document_id"] for row in rows if row["document_id"]
                    ),
                    "file_names": frozenset(
                        row["file_name"] for row in rows if row["file_name"]
                    ),
                }
    except Exception as e:
        logger.error(f"[DB] Error getting SDAT import index: {e}")
        raise
