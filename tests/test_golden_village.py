# SPDX-License-Identifier: AGPL-3.0-or-later
"""A copied village must be what the product's own seeding would have built."""

import json
import os
from pathlib import Path

import psycopg2
import pytest
from psycopg2 import sql
from psycopg2.extensions import make_dsn

import sandbox_runtime
from tests import golden_village

pytestmark = pytest.mark.integration

# Random by design, or derived from a registration code or the seeding time.
IDENTITY = {
    "key_id",
    "secret_hash",
    "input_fingerprint",
    "calculated_values_fingerprint",
    "content_fingerprint",
    "source_fingerprint",
    "fingerprint",
    "certificate_sha256",
    "assignment_recorded_at",
}
# The seed sets these itself. Any other timestamp records when it ran, so only
# whether it is set can be compared.
SEEDED_TIMES = {
    "measured_at",
    "period_start",
    "period_end",
    "effective_from",
    "effective_to",
    "assignment_effective_from",
    "assignment_effective_until",
}
SCHEMA = (
    """SELECT c.relname, c.relkind::text, r.rolname, c.relacl::text
       FROM pg_class c JOIN pg_roles r ON r.oid = c.relowner
       WHERE c.relnamespace = 'public'::regnamespace ORDER BY 1, 2""",
    """SELECT conrelid::regclass::text, conname, pg_get_constraintdef(oid)
       FROM pg_constraint
       WHERE connamespace = 'public'::regnamespace ORDER BY 1, 2""",
    """SELECT tablename, indexname, indexdef
       FROM pg_indexes WHERE schemaname = 'public' ORDER BY 1, 2""",
    """SELECT tgrelid::regclass::text, tgname, pg_get_triggerdef(oid)
       FROM pg_trigger WHERE NOT tgisinternal ORDER BY 1, 2""",
    """SELECT p.oid::regprocedure::text, r.rolname, p.prosrc
       FROM pg_proc p JOIN pg_roles r ON r.oid = p.proowner
       WHERE p.pronamespace = 'public'::regnamespace ORDER BY 1""",
    """SELECT sequencename, sequenceowner, last_value
       FROM pg_sequences WHERE schemaname = 'public'
         -- A worker that finds its village seeded repeats this insert, which
         -- takes a number even when the row exists. So does any restart.
         AND sequencename <> 'white_label_configs_id_seq' ORDER BY 1""",
    """SELECT r.rolname, d.datacl::text
       FROM pg_database d JOIN pg_roles r ON r.oid = d.datdba
       WHERE d.datname = current_database()""",
)


def _stable(value, volatile):
    if isinstance(value, dict):
        return {
            k: v is not None if k in volatile else _stable(v, volatile)
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_stable(item, volatile) for item in value]
    return value


@pytest.fixture
def postgres_bin():
    directory = os.environ.get(
        "OPENLEG_SANDBOX_POSTGRES_BIN", "/usr/lib/postgresql/16/bin"
    )
    if not (Path(directory) / "initdb").is_file():
        pytest.skip("requires local PostgreSQL 16 binaries")
    return directory


def _villages(tmp_path, postgres_bin, name):
    return sandbox_runtime.Villages(
        tmp_path / name,
        postgres_bin=postgres_bin,
        max_workspaces=3,
        lifetime_seconds=600,
    )


def _state(manager, workspace):
    """Read a village's schema and rows, with its random values made neutral."""
    name = workspace["name"]
    codes = json.loads((workspace["directory"] / "fixture.json").read_text())[
        "household_identities"
    ]
    connection = psycopg2.connect(make_dsn(manager.postgres.dsn, dbname=name))
    try:
        with connection.cursor() as cursor:
            schema = []
            for query in SCHEMA:
                cursor.execute(query)
                schema.append(cursor.fetchall())
            cursor.execute(
                """SELECT table_name, column_name, data_type, column_default, is_nullable
                   FROM information_schema.columns WHERE table_schema = 'public'
                   ORDER BY 1, 2"""
            )
            columns = cursor.fetchall()
            volatile = IDENTITY | {
                column
                for _, column, kind, *_ in columns
                if kind.startswith("timestamp") and column not in SEEDED_TIMES
            }
            rows = {}
            for table in [r[0] for r in schema[0] if r[1] == "r"]:
                cursor.execute(
                    sql.SQL("SELECT to_jsonb(t) FROM {} t").format(
                        sql.Identifier(table)
                    )
                )
                rows[table] = sorted(
                    json.dumps(_stable(row, volatile), sort_keys=True)
                    for (row,) in cursor.fetchall()
                )
    finally:
        connection.close()
    text = json.dumps([*schema, columns, rows]).replace(name, "VILLAGE")
    # Billing evidence repeats the registration codes; compare their places.
    for household, code in codes.items():
        text = text.replace(code, f"CODE {household}")
    return json.loads(text), codes


def test_a_copied_village_matches_one_seeded_from_scratch(
    tmp_path, postgres_bin, monkeypatch
):
    fresh = _villages(tmp_path, postgres_bin, "fresh")
    try:
        expected, fresh_codes = _state(
            fresh, fresh.create("https://a.example", "fr_CH")
        )
    finally:
        fresh.close()
    golden_village.install(monkeypatch, postgres_bin)
    copied = _villages(tmp_path, postgres_bin, "copied")
    try:
        # Two copies, then one seeded from scratch because no template is left.
        villages = [copied.create("http://localhost") for _ in range(3)]
        states = [_state(copied, village) for village in villages]
        assert copied.postgres.unused == []
        for part in zip(expected, *(state for state, _ in states), strict=True):
            assert all(found == part[0] for found in part[1:])
        codes = [code for _, found in states for code in found.values()]
        codes += fresh_codes.values()
        assert len(set(codes)) == len(codes) == 24
        # Copies must not own anything that outlives them.
        assert all(copied.destroy(village["id"]) for village in villages)
    finally:
        copied.close()
