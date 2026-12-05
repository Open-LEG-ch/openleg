#!/bin/sh
# SPDX-License-Identifier: AGPL-3.0-or-later
set -eu

: "${OPENLEG_DB_OWNER_PASSWORD:?Set OPENLEG_DB_OWNER_PASSWORD before initializing PostgreSQL}"
: "${OPENLEG_APP_DB_PASSWORD:?Set OPENLEG_APP_DB_PASSWORD before initializing PostgreSQL}"

psql --no-psqlrc --set=ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" <<'SQL'
\getenv db POSTGRES_DB
\getenv owner_password OPENLEG_DB_OWNER_PASSWORD
\getenv app_password OPENLEG_APP_DB_PASSWORD

BEGIN;
CREATE ROLE openleg_owner LOGIN PASSWORD :'owner_password';
CREATE ROLE openleg_app LOGIN PASSWORD :'app_password';
-- The Compose backup job connects over the local PostgreSQL socket.
CREATE ROLE openleg_backup LOGIN;
GRANT pg_read_all_data TO openleg_backup;
ALTER DATABASE :"db" OWNER TO openleg_owner;
REVOKE CONNECT, CREATE, TEMPORARY ON DATABASE :"db" FROM PUBLIC;
GRANT CONNECT ON DATABASE :"db" TO openleg_app, openleg_backup;
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
-- Functions the owner creates later, including restored ones, are not
-- executable by PUBLIC; migrations grant the runtime role what it needs.
ALTER DEFAULT PRIVILEGES FOR ROLE openleg_owner REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC;
COMMIT;
SQL
