# SPDX-License-Identifier: AGPL-3.0-or-later
"""Private VNB process entries, their versioned facts and LEG links.

OpenLEG admin routes call these functions. The formation view of a LEG
workspace reads only ``current_facts_for_community`` for its own LEG. No
public page, API, sitemap, site search, registry page or export reads these
tables.
"""

import psycopg2.errors

_ENTRY_COLUMNS = "entry_id, vnb_name, elcom_operator_name, created_at, updated_at"


class DuplicateEntry(Exception):
    """Another entry already uses this VNB name."""


class SourceCaseMissing(Exception):
    """The contact case a fact would cite no longer exists."""


def _get_connection():
    import database

    return database.get_connection()


def create_entry(vnb_name, elcom_operator_name, *, created_by):
    try:
        with _get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                """INSERT INTO vnb_process_entries
                (vnb_name, elcom_operator_name, created_by)
                VALUES (%s, %s, %s) RETURNING entry_id""",
                (vnb_name, elcom_operator_name, created_by),
            )
            return cur.fetchone()["entry_id"]
    except psycopg2.errors.UniqueViolation as exc:
        raise DuplicateEntry(vnb_name) from exc


def update_entry(entry_id, vnb_name, elcom_operator_name):
    """Rename an entry; return False when it does not exist."""
    try:
        with _get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                """UPDATE vnb_process_entries
                SET vnb_name = %s, elcom_operator_name = %s, updated_at = now()
                WHERE entry_id = %s""",
                (vnb_name, elcom_operator_name, entry_id),
            )
            return cur.rowcount == 1
    except psycopg2.errors.UniqueViolation as exc:
        raise DuplicateEntry(vnb_name) from exc


def list_entries():
    with _get_connection() as conn, conn.cursor() as cur:
        cur.execute(f"""
            SELECT {_ENTRY_COLUMNS},
                (SELECT count(DISTINCT f.kind) FROM vnb_process_facts f
                 WHERE f.entry_id = e.entry_id) AS fact_kinds,
                (SELECT count(*) FROM vnb_process_links l
                 WHERE l.entry_id = e.entry_id) AS linked_legs
            FROM vnb_process_entries e
            ORDER BY lower(vnb_name), entry_id
        """)
        return [dict(row) for row in cur.fetchall()]


def entry_exists(entry_id):
    """Whether the entry exists; tells an internal job nothing else."""
    with _get_connection() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT 1 FROM vnb_process_entries WHERE entry_id = %s", (entry_id,)
        )
        return cur.fetchone() is not None


def get_entry(entry_id):
    """Return the entry with every fact version (newest first) and its LEGs."""
    with _get_connection() as conn, conn.cursor() as cur:
        cur.execute(
            f"SELECT {_ENTRY_COLUMNS} FROM vnb_process_entries WHERE entry_id = %s",
            (entry_id,),
        )
        entry = cur.fetchone()
        if entry is None:
            return None
        cur.execute(
            """SELECT f.kind, f.version, f.value, f.source_kind, f.source_url,
                f.source_note, f.source_case_id, c.reference AS source_case_reference,
                f.observed_on, f.verification_status, f.recorded_by, f.recorded_at
            FROM vnb_process_facts f
            LEFT JOIN contact_cases c
                ON f.source_kind = 'contact_case' AND c.id::text = f.source_case_id
            WHERE f.entry_id = %s
            ORDER BY f.kind, f.version DESC""",
            (entry_id,),
        )
        facts = [dict(row) for row in cur.fetchall()]
        cur.execute(
            """SELECT l.community_id, c.name, l.linked_at
            FROM vnb_process_links l
            JOIN communities c ON c.community_id = l.community_id
            WHERE l.entry_id = %s ORDER BY c.name, l.community_id""",
            (entry_id,),
        )
        links = [dict(row) for row in cur.fetchall()]
    return {**dict(entry), "facts": facts, "links": links}


def record_fact(entry_id, fact, *, recorded_by):
    """Append the next version of one fact kind; None when the entry is missing.

    ``fact`` holds kind, value, source_kind, source_url, source_note,
    source_case_id, observed_on and verification_status.
    """
    with _get_connection() as conn, conn.cursor() as cur:
        # The entry lock serializes version numbers for all of its kinds.
        cur.execute(
            "SELECT 1 FROM vnb_process_entries WHERE entry_id = %s FOR NO KEY UPDATE",
            (entry_id,),
        )
        if cur.fetchone() is None:
            return None
        if fact.get("source_kind") == "contact_case":
            # Holding the case until commit keeps the retention purge, which
            # skips locked cases, from deleting the evidence under this fact.
            cur.execute(
                "SELECT 1 FROM contact_cases WHERE id::text = %s FOR KEY SHARE",
                (fact["source_case_id"],),
            )
            if cur.fetchone() is None:
                raise SourceCaseMissing
        cur.execute(
            """INSERT INTO vnb_process_facts
            (entry_id, kind, version, value, source_kind, source_url, source_note,
             source_case_id, observed_on, verification_status, recorded_by)
            SELECT %(entry_id)s, %(kind)s, COALESCE(max(version), 0) + 1, %(value)s,
                %(source_kind)s, %(source_url)s, %(source_note)s, %(source_case_id)s,
                %(observed_on)s, %(verification_status)s, %(recorded_by)s
            FROM vnb_process_facts WHERE entry_id = %(entry_id)s AND kind = %(kind)s
            RETURNING version""",
            {
                "source_url": None,
                "source_note": None,
                "source_case_id": None,
                **fact,
                "entry_id": entry_id,
                "recorded_by": recorded_by,
            },
        )
        return cur.fetchone()["version"]


def facts_citing_case(case_id):
    """Fact versions that name this contact case as their source, oldest first."""
    with _get_connection() as conn, conn.cursor() as cur:
        cur.execute(
            """SELECT f.entry_id, e.vnb_name, f.kind, f.version, f.value,
                f.observed_on, f.verification_status, f.recorded_at
            FROM vnb_process_facts f
            JOIN vnb_process_entries e ON e.entry_id = f.entry_id
            WHERE f.source_kind = 'contact_case' AND f.source_case_id = %s
            ORDER BY f.recorded_at, f.fact_id""",
            (str(case_id),),
        )
        return [dict(row) for row in cur.fetchall()]


def cited_case_ids(cur, case_ids):
    """The ids among ``case_ids`` that a fact version names as its source."""
    if not case_ids:
        return set()
    cur.execute(
        """SELECT DISTINCT source_case_id FROM vnb_process_facts
        WHERE source_kind = 'contact_case' AND source_case_id = ANY(%s)""",
        ([str(case_id) for case_id in case_ids],),
    )
    return {int(row["source_case_id"]) for row in cur.fetchall()}


def link_community(community_id, entry_id, *, linked_by):
    """Link a LEG to this entry, replacing any earlier link of that LEG.

    Return False when the LEG or the entry does not exist.
    """
    try:
        with _get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                """INSERT INTO vnb_process_links (community_id, entry_id, linked_by)
                VALUES (%s, %s, %s)
                ON CONFLICT (community_id) DO UPDATE
                SET entry_id = EXCLUDED.entry_id, linked_by = EXCLUDED.linked_by,
                    linked_at = now()""",
                (community_id, entry_id, linked_by),
            )
            return True
    except psycopg2.errors.ForeignKeyViolation:
        return False


def unlink_community(community_id, entry_id):
    with _get_connection() as conn, conn.cursor() as cur:
        cur.execute(
            "DELETE FROM vnb_process_links WHERE community_id = %s AND entry_id = %s",
            (community_id, entry_id),
        )
        return cur.rowcount == 1


def current_facts_for_community(community_id):
    """The linked entry's current fact versions for one LEG, or None unlinked.

    The caller passes the community id of an authorized LEG context; this read
    never takes an entry id. Sources and admin notes stay out of the result.
    """
    # One statement, so the link and the facts come from the same snapshot.
    with _get_connection() as conn, conn.cursor() as cur:
        cur.execute(
            """SELECT e.vnb_name, f.kind, f.value, f.observed_on,
                f.verification_status
            FROM vnb_process_links l
            JOIN vnb_process_entries e ON e.entry_id = l.entry_id
            LEFT JOIN LATERAL (
                SELECT DISTINCT ON (kind) kind, value, observed_on,
                    verification_status
                FROM vnb_process_facts WHERE entry_id = e.entry_id
                ORDER BY kind, version DESC
            ) f ON true
            WHERE l.community_id = %s
            ORDER BY f.kind""",
            (community_id,),
        )
        rows = cur.fetchall()
    if not rows:
        return None
    facts = [
        {
            "kind": row["kind"],
            "value": row["value"],
            "observed_on": row["observed_on"],
            "verification_status": row["verification_status"],
        }
        for row in rows
        if row["kind"] is not None
    ]
    return {"vnb_name": rows[0]["vnb_name"], "facts": facts}
