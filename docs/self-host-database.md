# PostgreSQL roles for self-hosting

New Docker Compose installs create separate PostgreSQL logins on first use.
The same setup applies to the quickstart installer.

- `openleg` bootstraps PostgreSQL. Keep this administrator credential out of
  the Flask service.
- `openleg_owner` owns the database and application objects. The one-shot
  `migrate` service uses this login and must succeed before Flask starts.
- `openleg_app` runs Flask. It gets the table privileges used by the app,
  `USAGE` and `SELECT` on sequences, and read access to the schema revision.
  For example, analytics accepts inserts, and invoice lifecycle history
  accepts reads and inserts. The exceptions to the default table grants live
  in `store/schema_migrations.py`. New objects get the owner's default table
  and sequence grants.
- `openleg_backup` runs `pg_dump` through the local PostgreSQL socket in
  Compose. It uses PostgreSQL's `pg_read_all_data` role, which covers every
  database the backup login can connect to. For a shared cluster, grant
  `CONNECT`, schema `USAGE`, and explicit `SELECT` on the app tables and
  sequences, including default privileges for new objects.

The app uses PostgreSQL built-ins, including advisory locks, with their
standard EXECUTE privileges. The advisory catalog's explicit table locks
work with its DML grants. The owner installs OpenLEG's trigger functions.
PostgreSQL checks EXECUTE when the trigger is installed and fires it on runtime
writes. The app needs no grant on those functions. The owner also installs a
function that the public-schema LEG archive restore calls to lock and advance
its sequences in the same transaction as the restored rows. It uses the
table's stored IDs and the sequence's current position. The migration grants
only the runtime login access to that function besides its owner.

For routine database work, use a named operator login per person and grant the
specific access they need. Give operators read access for inspection or
explicit write access to the tables they maintain. Use the owner credential
for schema maintenance or restore, and reserve the bootstrap superuser for
cluster administration.

## Run migrations

With Compose, set distinct `POSTGRES_PASSWORD`, `OPENLEG_DB_OWNER_PASSWORD`,
and `OPENLEG_APP_DB_PASSWORD` in `.env`. Use URL-safe passwords, for example
the output of `openssl rand -hex 24`. The installer generates them on fresh
installs. Compose requires these values before PostgreSQL starts, including
when the quickstart override is used. `docker compose up -d --build` builds the
migration and Flask services from the same checkout and starts them in order.
To run the migration job on its own, use `docker compose run --build --rm migrate`.

For a custom deployment, provision the database, owner and runtime login first.
Use the same app schema in both roles' search paths. The migration grants
`CONNECT` and revokes direct `CREATE` on the app schema and `CREATE` and
`TEMPORARY` on the database from the runtime login. It preserves database
grants to `PUBLIC` because custom deployments may share the database with
other roles. PostgreSQL grants database `TEMPORARY` to `PUBLIC` by default.
On a shared database, grant required privileges to the roles that use them
before revoking them from `PUBLIC`. Remove any remaining grants the runtime
inherits that allow database or schema object creation. The Compose bootstrap
and upgrade steps revoke the database privileges from `PUBLIC` on the
dedicated OpenLEG database.

Run this command with the new release's code before starting the app.

```bash
# Supply MIGRATION_DATABASE_URL securely to this process.
OPENLEG_APP_DB_ROLE=openleg_app python -m db_migrate
```

The command uses `MIGRATION_DATABASE_URL` if set, or `DATABASE_URL` for a
single-role deployment. Match the app's `OPENLEG_SITE_RELEASE_ENABLED` setting
so the command applies the extended recipient locale constraints when needed.
The app uses only `DATABASE_URL`. It can start against a current schema
without DDL access. If the schema is behind, a restricted runtime role gets an
error with the migration command. A legacy single-role deployment may still
migrate at startup in `warn` mode when the login has the needed DDL rights.
Read-only release validation accepts a legacy owner connection without a
revision table. An empty or outdated revision table requires a migration.

`OPENLEG_DB_PRIVILEGE_CHECK=warn` is the default. It logs a security warning
if the runtime login is a superuser, owns the app schema or tables, can act as
an owner, or has app schema `CREATE` or database `CREATE` or `TEMPORARY`.
After switching `DATABASE_URL` and checking startup, set
`OPENLEG_DB_PRIVILEGE_CHECK=require` to refuse elevated logins.
Production deployment in `openleg-ops` should invoke the migration command
with the owner credential during candidate initialization. Supply only the
runtime URL to the app and enable `require` once production uses separate
roles.

## Upgrade an existing Compose database

PostgreSQL runs its init scripts only on an empty data volume. Follow these
steps before starting the new Compose stack on an existing volume.

1. Stop writes and take a backup with the old Compose stack. Stop Flask and
   leave PostgreSQL running. Add fresh `OPENLEG_DB_OWNER_PASSWORD` and
   `OPENLEG_APP_DB_PASSWORD` values to `.env`, and set
   `OPENLEG_DB_PRIVILEGE_CHECK=warn`.
2. Open `docker compose exec postgres psql -U openleg -d openleg`. For the
   stock Compose database, run the SQL below as the original bootstrap
   administrator. Enter the corresponding `.env` values when psql prompts.
   The ownership transfer assumes `public` is dedicated to OpenLEG.
3. Run `docker compose up -d --build` with the new checkout. The migration
   service uses `openleg_owner` and grants the runtime access.
   Compose sets Flask's `DATABASE_URL` to `openleg_app`. For custom
   deployments, update `DATABASE_URL` after the migration succeeds.
4. Check `/livez` and the Flask logs. Set `OPENLEG_DB_PRIVILEGE_CHECK=require`
   and recreate Flask to enable enforcement.

```sql
\set ON_ERROR_STOP on
BEGIN;
CREATE ROLE openleg_owner LOGIN;
\password openleg_owner
CREATE ROLE openleg_app LOGIN;
\password openleg_app
CREATE ROLE openleg_backup LOGIN;
GRANT pg_read_all_data TO openleg_backup;

ALTER DATABASE openleg OWNER TO openleg_owner;
ALTER SCHEMA public OWNER TO pg_database_owner;
REVOKE CONNECT, CREATE, TEMPORARY ON DATABASE openleg FROM PUBLIC;
GRANT CONNECT ON DATABASE openleg TO openleg_app, openleg_backup;
REVOKE CREATE ON SCHEMA public FROM PUBLIC;

-- Table ownership also transfers any sequences attached to table columns.
SELECT format('ALTER TABLE %I.%I OWNER TO openleg_owner', n.nspname, c.relname)
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p')
  AND c.relowner = 'openleg'::regrole
\gexec
SELECT format('ALTER %s %I.%I OWNER TO openleg_owner',
              CASE c.relkind WHEN 'v' THEN 'VIEW' WHEN 'S' THEN 'SEQUENCE' END,
              n.nspname, c.relname)
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname = 'public' AND c.relkind IN ('v', 'S')
  AND c.relowner = 'openleg'::regrole
\gexec
SELECT format('ALTER FUNCTION %s OWNER TO openleg_owner', p.oid::regprocedure)
FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
WHERE n.nspname = 'public' AND p.prokind = 'f'
  AND p.proowner = 'openleg'::regrole
\gexec
COMMIT;
```

The updated `scripts/openleg backup` omits owners and grants. Restore into an
empty, provisioned database as the owner, then rerun the migration command to
grant runtime access. `scripts/openleg restore` does both, and before loading
it removes PostgreSQL's default `EXECUTE` grant to `PUBLIC` for functions the
owner creates, so restored functions stay private even if the migration fails.
Start the app only after the migration has finished.

For a manual restore into a custom database, connect as the role that will
load the dump and run this first, then load the dump and run the migration:

```sql
ALTER DEFAULT PRIVILEGES REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC;
-- Repeat for every schema the dump restores into (public by default),
-- in case a schema-specific default was ever configured.
ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC;
```

Older dumps may contain ownership and grant statements
for the old roles. Restore those with the matching roles and follow the
ownership transfer above. A rollback to an app release that runs DDL on every
startup needs a schema-owner connection for that release.

## Update the schema in a release

Increment `SCHEMA_REVISION` in `store/schema_migrations.py` whenever a schema
change or migration backfill lands, including changes inside schema helpers.
The migration records the revision and applies runtime grants in the same
transaction as the DDL.
