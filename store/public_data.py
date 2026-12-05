# SPDX-License-Identifier: AGPL-3.0-or-later
"""Storage for held public deliveries and comparisons with published values."""

from contextlib import contextmanager

from psycopg2.extras import Json

_REPORTER_PUBLISHED = """
    data_sources->'energie_reporter' = 'true'::jsonb
    OR solar_potential_pct IS NOT NULL OR ev_share_pct IS NOT NULL
    OR renewable_heating_pct IS NOT NULL
    OR electricity_consumption_mwh IS NOT NULL
    OR renewable_production_mwh IS NOT NULL
"""


def create_tables(cur):
    # Preserve legacy stub capacity ownership before Reporter adds measurements.
    cur.execute(f"""
        UPDATE municipality_profiles
        SET data_sources = data_sources || '{{"sonnendach_installed_kwp": true}}'::jsonb
        WHERE solar_installed_kwp IS NOT NULL
          AND data_sources->'sonnendach' = 'true'::jsonb
          AND data_sources->'sonnendach_installed_kwp' IS DISTINCT FROM 'true'::jsonb
          AND data_sources->'reporter_installed_kwp' IS DISTINCT FROM 'true'::jsonb
          AND name = '' AND COALESCE(UPPER(kanton), '') IN ('', 'ZH')
          AND population IS NULL AND energy_transition_score IS NULL
          AND ({_REPORTER_PUBLISHED}) IS NOT TRUE
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS public_data_holds (
            id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            source TEXT NOT NULL,
            scope TEXT NOT NULL,
            rule TEXT NOT NULL,
            fingerprint TEXT NOT NULL UNIQUE,
            released_fingerprint TEXT,
            baseline TEXT NOT NULL,
            held_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
            payload JSONB,
            decision TEXT CHECK (decision IN ('released', 'discarded')),
            reviewed_by TEXT,
            reviewed_at TIMESTAMPTZ,
            CHECK ((decision IS NULL AND payload IS NOT NULL
                    AND reviewed_by IS NULL AND reviewed_at IS NULL)
                   OR (decision IS NOT NULL AND payload IS NULL
                       AND reviewed_by IS NOT NULL AND reviewed_at IS NOT NULL))
        )
    """)
    cur.execute("""
        ALTER TABLE public_data_holds
            ADD COLUMN IF NOT EXISTS delivery_id TEXT,
            ADD COLUMN IF NOT EXISTS reporter_write_baseline TEXT,
            ADD COLUMN IF NOT EXISTS reporter_relabel_members JSONB,
            ADD COLUMN IF NOT EXISTS forecast_release_token TEXT,
            ADD COLUMN IF NOT EXISTS alert_attempts INTEGER NOT NULL DEFAULT 0,
            ADD COLUMN IF NOT EXISTS alert_sent BOOLEAN NOT NULL DEFAULT FALSE,
            ADD COLUMN IF NOT EXISTS forecast_release_by TEXT,
            ADD COLUMN IF NOT EXISTS forecast_release_attempted BOOLEAN
    """)
    # Pending legacy holds still have enough data to recover outbound relabels.
    cur.execute("""
        UPDATE public_data_holds
        SET reporter_relabel_members = (
            SELECT jsonb_object_agg(row->>'bfs_number', COALESCE(UPPER(row->>'kanton'), ''))
            FROM jsonb_array_elements(payload) row
        )
        WHERE source = 'energie_reporter' AND scope ~ '^[A-Z]{2}$' AND scope <> 'CH'
          AND reporter_write_baseline IS NULL AND reporter_relabel_members IS NULL
          AND payload IS NOT NULL
          AND EXISTS (
              SELECT 1 FROM jsonb_array_elements(payload) row
              WHERE UPPER(row->>'kanton') <> scope
          )
    """)
    cur.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS public_data_forecast_release
        ON public_data_holds (source) WHERE forecast_release_by IS NOT NULL
    """)
    cur.execute("""
        CREATE INDEX IF NOT EXISTS public_data_held_delivery
        ON public_data_holds (source, scope, delivery_id)
        WHERE decision IS DISTINCT FROM 'released'
    """)
    cur.execute("""
        CREATE INDEX IF NOT EXISTS public_data_released_fingerprint
        ON public_data_holds (released_fingerprint)
        WHERE released_fingerprint IS NOT NULL
    """)


@contextmanager
def public_data_transaction():
    import database

    with database.get_connection() as conn, conn.cursor() as cur:
        yield cur


def lock_public_data_bulk(cur, *, wait=True):
    if wait:
        cur.execute("SELECT pg_advisory_xact_lock(hashtext('public-data-bulk'), 0)")
        return True
    cur.execute(
        "SELECT pg_try_advisory_xact_lock(hashtext('public-data-bulk'), 0) AS locked"
    )
    return cur.fetchone()["locked"]


def reporter_write_baseline_rows(cur, bfs_numbers):
    # ElCom and Sonnendach can create unnamed profiles with a default canton.
    # Retained Sonnendach capacity carries no Reporter data to compare.
    cur.execute(
        f"""
        SELECT * FROM municipality_profiles
        WHERE bfs_number = ANY(%s)
          AND (
              name <> '' OR UPPER(kanton) NOT IN ('', 'ZH') OR population IS NOT NULL
              OR ({_REPORTER_PUBLISHED}) OR energy_transition_score IS NOT NULL
              OR (
                  solar_installed_kwp IS NOT NULL
                  AND (
                      data_sources->'reporter_installed_kwp' = 'true'::jsonb
                      OR (
                          data_sources->'sonnendach_installed_kwp' IS DISTINCT FROM 'true'::jsonb
                          AND data_sources->'sonnendach' IS DISTINCT FROM 'true'::jsonb
                      )
                  )
              )
          )
        """,
        (bfs_numbers,),
    )
    return cur.fetchall()


def public_data_baseline(cur, source, scope):
    if source == "elcom":
        bfs, year = map(int, scope.split(":"))
        cur.execute(
            """
            SELECT * FROM elcom_tariffs
            WHERE bfs_number = %s AND year = (
                SELECT MAX(year) FROM elcom_tariffs
                WHERE bfs_number = %s AND year <= %s
            )
            """,
            (bfs, bfs, year),
        )
    elif source == "energie_reporter":
        cur.execute(
            f"""
            SELECT * FROM municipality_profiles
            WHERE ({_REPORTER_PUBLISHED})
              AND (%s = 'CH' OR UPPER(kanton) = %s OR bfs_number::text = %s)
            """,
            (scope, scope, scope),
        )
    elif source == "sonnendach":
        cur.execute(
            "SELECT * FROM sonnendach_municipal WHERE %s = 'CH' OR bfs_number::text = %s",
            (scope, scope),
        )
    else:
        raise ValueError("Unknown public data source")
    return cur.fetchall()


def published_reporter_cantons(cur, bfs_numbers):
    # Unnamed profiles created without Reporter data default to ZH.
    cur.execute(
        f"""
        SELECT bfs_number, UPPER(kanton) AS kanton
        FROM municipality_profiles
        WHERE bfs_number = ANY(%s) AND kanton <> ''
          AND (UPPER(kanton) <> 'ZH' OR name <> '' OR ({_REPORTER_PUBLISHED}))
        """,
        (bfs_numbers,),
    )
    return {row["bfs_number"]: row["kanton"] for row in cur.fetchall()}


def find_reporter_municipality_hold_scopes(cur, scopes):
    cur.execute(
        """
        SELECT DISTINCT scope FROM public_data_holds
        WHERE source = 'energie_reporter' AND scope = ANY(%s)
          AND decision IS DISTINCT FROM 'released'
        ORDER BY scope
        """,
        (scopes,),
    )
    return [row["scope"] for row in cur.fetchall()]


def find_reporter_relabel_holds(cur, bfs_numbers):
    cur.execute(
        """
        SELECT scope, reporter_relabel_members
        FROM public_data_holds
        WHERE source = 'energie_reporter'
          AND decision IS DISTINCT FROM 'released'
          AND reporter_relabel_members ?| %s::text[]
        ORDER BY id
        """,
        ([str(bfs) for bfs in bfs_numbers],),
    )
    return cur.fetchall()


def find_public_data_holds(cur, source, scope, delivery_id):
    cur.execute(
        """
        SELECT id, source, scope, rule, delivery_id, fingerprint, baseline,
               CASE WHEN delivery_id IS NULL THEN payload END AS payload
        FROM public_data_holds
        WHERE source = %s AND scope = %s AND decision IS DISTINCT FROM 'released'
          AND (delivery_id = %s OR delivery_id IS NULL)
        ORDER BY id
        """,
        (source, scope, delivery_id),
    )
    return cur.fetchall()


def save_public_data_hold(
    cur,
    source,
    scope,
    rule,
    fingerprint,
    baseline,
    payload,
    delivery_id,
    *,
    reporter_write_baseline,
    reporter_relabel_members,
):
    cur.execute(
        """
        INSERT INTO public_data_holds
            (source, scope, rule, fingerprint, baseline, payload, delivery_id,
             reporter_write_baseline, reporter_relabel_members)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (fingerprint) DO NOTHING RETURNING id, source, rule, scope
        """,
        (
            source,
            scope,
            rule,
            fingerprint,
            baseline,
            Json(payload),
            delivery_id,
            reporter_write_baseline,
            Json(reporter_relabel_members) if reporter_relabel_members else None,
        ),
    )
    created = cur.fetchone()
    if created:
        return created, True
    cur.execute(
        "SELECT id, source, rule, scope FROM public_data_holds WHERE fingerprint = %s",
        (fingerprint,),
    )
    return cur.fetchone(), False


def set_public_data_delivery_id(cur, batch_id, delivery_id):
    cur.execute(
        """
        UPDATE public_data_holds SET delivery_id = %s
        WHERE id = %s AND delivery_id IS NULL AND payload IS NOT NULL
        """,
        (delivery_id, batch_id),
    )


def lock_public_data_alert(cur, batch_id):
    cur.execute(
        """
        SELECT id FROM public_data_holds
        WHERE id = %s AND decision IS NULL AND NOT alert_sent AND alert_attempts < 3
        FOR UPDATE
        """,
        (batch_id,),
    )
    return cur.fetchone() is not None


def record_public_data_alert(cur, batch_id, sent):
    cur.execute(
        """
        UPDATE public_data_holds SET alert_attempts = alert_attempts + 1, alert_sent = %s
        WHERE id = %s
        """,
        (sent, batch_id),
    )


def list_public_data_holds():
    with public_data_transaction() as cur:
        cur.execute("""
            SELECT id, source, scope, rule, held_at, decision, reviewed_by, reviewed_at
            FROM public_data_holds
            ORDER BY (decision IS NULL) DESC, id DESC LIMIT 100
        """)
        return cur.fetchall()


def get_public_data_hold(cur, batch_id, *, lock=False):
    if lock:
        cur.execute(
            "SELECT * FROM public_data_holds WHERE id = %s FOR UPDATE", (batch_id,)
        )
    else:
        cur.execute(
            "SELECT source, scope, decision FROM public_data_holds WHERE id = %s",
            (batch_id,),
        )
    return cur.fetchone()


def decide_public_data_hold(cur, batch_id, decision, reviewer, released_fingerprint):
    cur.execute(
        """
        UPDATE public_data_holds SET decision = %s, reviewed_by = %s,
            reviewed_at = clock_timestamp(), released_fingerprint = %s, payload = NULL,
            forecast_release_by = NULL, forecast_release_attempted = NULL,
            forecast_release_token = NULL
        WHERE id = %s
        """,
        (decision, reviewer, released_fingerprint, batch_id),
    )


def set_forecast_release_intent(cur, batch_id, reviewer):
    cur.execute(
        """
        UPDATE public_data_holds
        SET forecast_release_by = %s, forecast_release_attempted = %s,
            forecast_release_token = NULL
        WHERE id = %s
        """,
        (reviewer, False if reviewer is not None else None, batch_id),
    )


def set_forecast_release_attempt(cur, batch_id, attempted, *, token=None):
    cur.execute(
        """
        UPDATE public_data_holds
        SET forecast_release_attempted = %s, forecast_release_token = %s
        WHERE id = %s
        """,
        (attempted, token, batch_id),
    )


def get_forecast_release_intent(cur):
    cur.execute("""
        SELECT id, source, delivery_id, baseline, payload,
               forecast_release_by, forecast_release_attempted
        FROM public_data_holds WHERE source = 'solar_forecast'
          AND forecast_release_by IS NOT NULL
        FOR UPDATE
    """)
    return cur.fetchone()


def public_data_release_matches(cur, fingerprint):
    cur.execute(
        "SELECT 1 FROM public_data_holds WHERE released_fingerprint = %s LIMIT 1",
        (fingerprint,),
    )
    return cur.fetchone() is not None


def read_public_data_payload(batch_id):
    with public_data_transaction() as cur:
        cur.execute("SELECT payload FROM public_data_holds WHERE id = %s", (batch_id,))
        row = cur.fetchone()
        return row["payload"] if row else None
