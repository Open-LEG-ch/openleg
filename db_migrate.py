# SPDX-License-Identifier: AGPL-3.0-or-later
"""Run the OpenLEG database migrations without starting the application."""

import logging
import os
from contextlib import closing

import psycopg2
from psycopg2.extras import RealDictCursor

from store.schema_migrations import apply_migrations, migration_namespace

logger = logging.getLogger(__name__)


def main():
    url = os.getenv("MIGRATION_DATABASE_URL") or os.getenv("DATABASE_URL")
    if not url:
        raise SystemExit(
            "Set MIGRATION_DATABASE_URL or DATABASE_URL to run migrations."
        )
    with closing(psycopg2.connect(url, cursor_factory=RealDictCursor)) as conn, conn:
        apply_migrations(
            conn,
            migration_namespace(conn),
            app_role=os.getenv("OPENLEG_APP_DB_ROLE", ""),
        )
    logger.info("[DB] Migration complete")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    main()
