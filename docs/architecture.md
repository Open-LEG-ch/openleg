# Architecture

OpenLEG is a Flask application for Swiss Lokale Elektrizitätsgemeinschaften.
This public repository contains product runtime code, tests, templates, public
docs, and CI. Production operations and secret handling belong outside this
repository.

The domain glossary and module map are maintained privately. This document
names the public seams and store modules.

## Runtime

- Flask serves product dashboards, forms, health checks, and JSON API routes. `app.py`
  provides the app factory `create_app(config=None, *, load_environment=True,
  check_database=True)`, which builds one configured `Flask` app and registers
  the blueprints on it. The container starts Gunicorn with `wsgi:app`, which
  loads the application from `wsgi.py`.
- PostgreSQL stores registrations, municipality profiles, tariffs, PV ranking
  data, metering data, consent records, and operational app state.
- Redis backs rate limiting, the tenant config cache, and short lived state.
- Caddy terminates TLS and proxies traffic to the Flask container.

The app refuses to start without a database. `create_app` raises
`RuntimeError("PostgreSQL required. Set DATABASE_URL.")` unless it is called with
`check_database=False`, which is what the tests do.

Scripts are the exception, and the trap is there. `database.init_db()` only
returns `False` when `psycopg2` is missing or `DATABASE_URL` is unset, and the
module reads `DATABASE_URL` at import time. A script must therefore call
`load_dotenv()` before importing `database`, or it runs against no database while
looking like it worked.

## Multi-tenancy

`tenant.init_tenant_middleware` registers a `before_request` hook that maps the
request hostname to a territory slug:

- `dietikon.openleg.ch` resolves to `dietikon`
- `openleg.ch`, `www.openleg.ch`, and `localhost` resolve to `zurich`
- Reserved service labels such as `api` and `admin` are not tenants.

The resolved config lands on `g.tenant` and is injected into every template by a
context processor. `render_city_template` prefers
`templates/cities/<territory>/<name>.html` and falls back to the shared
template, so a municipality gets branding, map bounds, and page overrides
without code changes.

## Blueprints

| Blueprint | Module | Prefix |
| --- | --- | --- |
| `main_bp` | `app.py` | none |
| `municipality_bp` | `municipality.py` | `/gemeinde` |
| `pilot_bp` | `municipality.py` | `/pilotgemeinde` |
| `registry_api_bp` | `leg_registry.py` | none |
| `public_api_bp` | `api_public.py` | `/api/v1` |
| `utility_bp` | `utility_portal.py` | `/utility` |
| `health_bp` | `health.py` | none |
| `admin_bp` | `admin.py` | none |
| `cron_bp` | `cron.py` | none |
| `rangliste_bp` | `rangliste.py` | `/rangliste` |
| `self_host_bp` | `self_host.py` | `/self-host`, `/install.sh` |
| `operator_api_bp` | `operator_api.py` | `/api/operator/v1`, `/leg/community` |
| `utility_intake_bp` | `utility_intake.py` | `/api/utility/v1/territories/{territory}` |
| `telemetry_bp` | `telemetry_routes.py` | `/api/telemetry/v1/communities/{community}/installations` |
| `equipment_bp` | `equipment_routes.py` | `/dashboard/equipment`, `/api/equipment/v1/records` |
| `advisory_bp` | `advisory_routes.py` | `/api/admin/advisories/v1`, `/dashboard/equipment/{id}/advisories` |
| `site_bp` | `site_release.py` | Public association, software, knowledge and participation destinations |
| `site_search_bp` | `site_search_routes.py` | `/suche`, `/api/search/suggestions` |
| `verein_bp` | `verein_routes.py` | `/verein` membership and private board administration |
| `events_bp` | `verein_event_routes.py` | `/veranstaltungen`, `/verein/vorstand/treffen` |
| `finance_bp` | `verein_finance_routes.py` | `/verein/finanzen`, `/verein/vorstand/finanzen` |
| `payments_bp` | `verein_payment_routes.py` | `/verein/spenden`, `/verein/vorstand/zahlungsempfaenger` |
| `contact_bp` | `contact_routes.py` | `/kontakt` public topic forms that open contact cases (only with AgentMail sending configured) |

The six association/site blueprints require `SITE_RELEASE_ENABLED`. They remain
registered when disabled so the public route contract is stable; requests return
404 until that switch is enabled. Actual intake has further formation, contact
and privacy prerequisites described in [association administration](verein-administration.md).

## Route map

The public website, ranking pages, legal pages, sitemap, and installer delivery
run from this public app. Authenticated dashboards remain separate product
routes. `PUBLIC_SITE_URL` is the explicit link seam for product templates.

The public entry and release invariants are normative in
`docs/public-site-release-contract.md`.

Application and API routes:

- `/` renders the public homepage. `/login` chooses the Eigentümer or Gemeinde
  dashboard. `/dashboard` and `/leg/*` drive registration, community formation, documents,
  and correspondence.
- `/meter-upload` accepts a meter file; `/api/meter-data/upload` ingests it.
- `/api/v1/*` is the unauthenticated public JSON API, documented at `/api/v1/docs`.
- `/api/operator/v1/*` is the credential-authenticated, community-scoped operator API.
- `/api/cron/*` runs scheduled work behind a cron secret.
- `/api/cron/process-billing` processes the previous complete month for every
  active community behind that cron secret.
- `/api/cron/import-sdat` runs due per-tenant SDAT schedules. Admins configure,
  inspect, and explicitly retry them under `/admin/sdat-schedules`.
- `/api/billing/community/<community_id>/period/<int:period_id>` returns one
  persisted draft billing period as JSON to admins.
- `/leg/community/<community_id>/billing` is the admin-gated approval
  workspace: a confirmed community admin reviews a reconciled draft and
  approves it, which issues one immutable invoice snapshot per participant.
  The same workspace delivers an issued invoice through its frozen channel,
  records payment, cancels unpaid invoices, links separately approved
  corrections, and displays the append-only lifecycle audit.
- `/admin/abrechnungen` renders the same persisted drafts as a read-only audit
  workspace with tariff, VNB reconciliation, provenance, and signed line items.
- `/dashboard/invoices` is the private member invoice list: an authenticated
  dashboard session sees only their own issued invoices.
  `/dashboard/invoices/<int:invoice_id>` renders one invoice's issuer, period,
  number, issue/due dates, VAT treatment, and charges/credits/total, and
  `/dashboard/invoices/<int:invoice_id>/pdf` downloads the identical figures
  as a PDF. Every value
  is read from the frozen, immutable invoice snapshot columns (`policy_
  snapshot`, `provenance_snapshot`, `line_items_snapshot`, `net_chf`,
  `vat_chf`, `gross_chf`) through `member_invoices.py`; nothing is
  recomputed from mutable billing tables or the current policy. A missing
  invoice_id and another participant's invoice_id return the identical 404;
  a corrupted snapshot or a storage outage both fail closed to a
  non-disclosing 503, never an invented value. All three routes are
  session-gated and `Cache-Control: no-store`.
  New invoices freeze the issuing LEG's ID and name in the provenance snapshot;
  older invoices show their already-frozen `community_id` and never consult a
  mutable community name.
- `/admin/*` and `/api/internal/*` sit behind an admin or internal token.

## Code map

- `app.py`: Flask product app, security policy, and the application factory.
  It wires Flask; the configuration it hands Flask comes from `app_config.py`.
- `app_config.py`: the application configuration as a value. Environment
  parsing, the token TTL bounds, and the `PUBLIC_SITE_URL` origin validation,
  with no Flask import.
- `tenant.py`: hostname to territory resolution, tenant config, template context.
- `database.py`: connection pool, the `get_connection` seam, schema creation,
  and the store re-exports. It holds no queries of its own.
- `store/`: per-domain repositories (see the data layer below).
- `api_public.py`: unauthenticated public JSON API.
- `municipality.py`: municipality onboarding, access, and dashboard routes.
  `POST /gemeinde/register` submits a pending claim and returns a generic
  acknowledgement. `POST /gemeinde/access/request` sends a dashboard link only
  to an approved address. The exchange binds the dashboard session to that
  municipality's approved claim.
- `store/municipality.py`: municipality records and claim review. A municipality
  can have several pending claims and at most one approved claim. Operators
  review claims at `GET /admin/municipality-claims` and submit decisions at
  `POST /admin/municipality-claims/<claim_id>/approve` or `/reject` with an admin
  browser grant and CSRF token.
- `leg_registry.py`: registry federation API and verification operations.
- `utility_portal.py`: EVU and VNB portal.
- `utility_intake.py`: territory-scoped Netzbetreiber bearer credentials for
  E66 and calculated-values intake. `calculated_values_intake.py` holds the
  request handlers it shares with the admin endpoints.
- `access_token.py`: magic-link access policy. One module, two kinds: the
  dashboard building and the municipality. `store/access_token.py` holds the SQL.
- `cron.py`: the scheduled-job surface. Every route on it requires
  `CRON_SECRET` and fails closed without one.
- `health.py`: health and liveness endpoints.
- `public_data.py`: open data adapters for ElCom, Energie Reporter, and
  Sonnendach, plus the Gemeindeprofil refresh policy that classifies source
  outcomes, preserves stored source-owned fields, and persists merged profiles.
- `neighbor_view.py`: neighbour read policy: anonymity radius, jittered map locations, provisional match summary.
- `billing_engine.py`: energy allocation and network discount computation.
- `billing_readings.py`: validated billing frames and VNB reconciliation from
  imported quarter-hour readings.
- `billing_runner.py`: fail-closed orchestration and persistence for one billing
  period.
- `billing_approval.py`: fail-closed approval validation. Turns one reconciled
  draft period into immutable per-participant invoice snapshots, requiring the
  canonical reconciliation shape, SHA-256 provenance, and a complete policy
  snapshot inside the `billing_policy` value domains.
- `billing_lifecycle.py`: validates issued, delivered, paid, cancelled, and
  corrected state transitions without reading or writing storage.
- `billing_workspace.py`: display-ready audit model for persisted billing drafts.
- `member_invoices.py`: display-ready read model for one member's own issued
  invoices, built strictly from the frozen invoice snapshot; fails closed
  with `MemberInvoiceDataError` on a malformed or non-finite snapshot rather
  than rendering an invented value, and renders the identical PDF through the
  public `document_generator.render_pdf_html` seam.
- `sdat_datahub.py`, `sdat_e66.py`, `sdat_import.py`, `sdat_ingestion.py`,
  `sdat_replies.py`, `meter_data.py`: meter data retrieval, SDAT parsing, the
  shared SDAT import, scheduled orchestration, protocol replies, and upload
  ingestion.
- `templates/`, `static/`, `tests/`, `scripts/`.

## Data layer

`database.py` owns the connection seam `get_connection`, idempotent schema
creation, and the domains that have not been extracted yet. Self-contained
domains move into `store/`, each resolving the seam through a lazy
`database.get_connection` lookup and re-exported at the end of `database.py`, so
`import database as db; db.<fn>()` keeps working unchanged.

Shipped stores: `store/access_token`, `store/analytics`, `store/api_client`,
`store/advisories`,
`store/billing`, `store/building`, `store/cluster`, `store/consent`,
`store/contact_case`,
`store/correspondence`, `store/dashboard_profile`, `store/document`,
`store/email_queue`, `store/equipment`, `store/formation_documents`, `store/meter`,
`store/metering`, `store/municipality`, `store/ops`, `store/profile`,
`store/ranking`, `store/referral`, `store/registry`, `store/sdat_ingestion`,
`store/sdat_replies`, `store/tenant`, `store/token`, `store/utility`,
`store/utility_intake`, `store/vnb_process_directory`.

New storage code for a cohesive domain goes into `store/`, not into
`database.py`.

### The extraction is finished

`database.py` now owns the connection pool, `get_connection`, the schema call,
and the re-export block, and nothing else. Every domain lives in `store/`.

New storage code for a cohesive domain gets its own module there. Nothing is
appended to `database.py`.

## Schema startup compatibility

Schema initialization retains the seven-column `verified_interest` projection
accepted by v0.1.21. Locale-aware reads join its selected source record. An
existing extended view is recreated transactionally without `CASCADE`; dependent
custom views block migration rather than being removed.

Live billing windows keep their partial uniqueness predicate under the legacy
index name `uq_billing_period_community_window`. The previous application's
initialization therefore skips recreating a full unique index over invalidated
and replacement periods.

VNB formation cases replace their full payload constraint with the partial
index `uq_vnb_submission_payload`, which excludes failed attempts. The previous
application starts, but its submission upsert cannot infer that index.

This preserves startup and tested record reads. Older billing code does not
understand VNB withdrawals or the new source certificates. Successful startup
does not establish financial-write compatibility or authorize image rollback
after new application state has been written; a separate verified recovery plan
is required.

## Verified municipality interest

`store/schema.py` defines the `verified_interest` view. It selects one verified
record per BFS municipality and `LOWER(email)`, without trimming historical
emails. Address-check registrations take priority over coverage requests. Within
each source, the newest creation timestamp wins, followed by the stable record
ID; missing timestamps sort last. Counts, recipients, and dashboard summaries in
`store/interest.py` use this selection. Operator exports retain the source rows.
Municipality-growth emails require the selected building record's persisted
`updates_opt_in`. Missing or false consent excludes that address, even when an
older building or coverage duplicate exists. Coverage-only recipients retain
their existing notification behavior. Consent does not alter aggregate counts.
Operator count cards cover all raw records, independently of the displayed
500-row list. Failed counts return JSON null and render "Nicht verfügbar".
Public pages still hide exact counts below three. Directory ordering treats one
and two as the same bucket, then sorts by name.

Registration saves the building and its verification token in one transaction.
The generic `save_token` helper accepts unsubscribe tokens only.
An existing verified profile rejects a different case-insensitive email with
HTTP 409 before any writes. Same-email updates retain verification. An unverified
profile can change email; this increments its verification revision and
invalidates older links. Confirmation locks the building before
consuming its revision-bound token, then verifies the building in that same
transaction. Invalid links return 404; write conflicts return 409 without
consuming the token. `interest_confirmation.py` runs downstream effects only
after that transaction commits. These effects remain best-effort and are not
replayed automatically after a failure.

Schema initialization invalidates unused legacy verification tokens that lack a
revision. They cannot safely be attached to the current email. Residents with
those links must register again for a fresh link. Unsubscribe tokens are not
changed. The migration is idempotent and preserves existing verified records.

`verification_requested_at` starts the unverified retention period on each
registration. It does not change the original creation date used by interest
summaries. Legacy rows without that timestamp keep their original retention age.

The existing `/unsubscribe` journey also issues one-hour deletion links for
coverage requests. Each link targets one existing record, never a future record
with the same email. GET displays the confirmation form; POST deletes the bound
record and its tokens in one transaction. An email with both intake sources gets
a link for each record.

## Data pipelines

Two independent paths feed the database. Public-safe commands and required
environment-variable names are documented in `docs/data-pipeline.md`.

- **Public open data**: `public_data.py` and `scripts/load_pv_data.py` load BFE,
  BFS, ElCom, Sonnendach, and Energie Reporter data into
  `municipality_profiles`, `elcom_tariffs`, and the PV panel. This feeds the
  Rangliste, the Gemeindeprofil, and the public API.
- **Citizen meter data**: `sdat_datahub.py` and `scripts/fetch_sdat.py` retrieve
  SDAT files from the Swisseldex Datahub;
  `sdat_import.py` parses E66 messages through `sdat_e66.py` and writes
  `metering_points`, `metering_point_readings`, and the `sdat_imports` ledger.
  `scripts/import_sdat.py` prints its structured outcomes for operators.
  `sdat_ingestion.py` runs the same import per tenant on the application's
  live pool and keeps only counts; its store holds schedules, advisory locks,
  and aggregate run reports.
  The `/meter-upload` page is a separate manual path that writes
  `meter_readings` per building.

`billing_readings.py` loads imported `metering_point_readings` into participant
frames. `billing_runner.py` validates tariff coverage, import provenance, and
VNB reconciliation, calls `generate_billing_summary`, and persists an immutable
draft `billing_periods` row. The secret-protected billing cron invokes this flow
for the previous complete month. Approval is the write seam: a confirmed
community admin approves a reconciled draft in the billing workspace, and
`billing_approval.approve_billing_period` owns the transaction and validates it through
`billing_approval.prepare_invoice_snapshots` and atomically issues one
immutable, timezone-aware `invoices` row per participant with frozen policy,
provenance, and line-item snapshots. `/admin/abrechnungen` stays a read-only
draft audit view. Admin lifecycle actions append actor, timestamp, previous and
new state, and supporting reason or reference to `invoice_lifecycle_events`;
they never update or delete the immutable invoice. Delivery uses a reservation
row around the external email boundary so retries never send a duplicate. If
the process cannot prove whether the external send completed, it neither sends
again nor changes the invoice state; the workspace requires the admin to check
the provider and explicitly confirm delivery. The member side is read-only
too: `member_invoices.py` turns one
issued invoice's frozen snapshot into the `/dashboard/invoices` list, its
private detail page, and its PDF download, without recomputing any figure. The
list and detail derive the current lifecycle status and correction links from
the append-only audit.

## Request flow

1. Caddy receives HTTPS traffic and forwards to Flask.
2. The tenant hook resolves the hostname and populates `g.tenant`.
3. Host, rate limit, and security middleware apply.
4. Route handlers read through `database.py` and the `store/` repositories.
5. Templates render HTML with tenant context and public-safe metadata, or API
   routes return JSON from stable read models.

Address routes cross the enrichment seam in `data_enricher.py`. That module
owns live and deterministic mock adapters, normalization, fallback selection,
and semantic source outcomes. The website and public HTTP adapters retain
request validation, tenant PLZ policy, response language and shape, and
neighbour matching.

## Verifying a guard

The public engineering contract in `docs/engineering-contract.md` requires every
security or privacy claim to be verified by mutation:
break the production code the test is meant to catch, confirm the suite goes
red, revert, confirm green.

`scripts/tdd_cycle.sh mutants` automates that check for the scope declared in
`[tool.mutmut]`. Its tracked scope covers billing policy and approval, meter
corrections, formation persistence and transitions, public-data refresh, and
address enrichment outcomes. It does not cover the whole repository, and it is
not meant to. A guard outside that scope, the neighbour consent gate or the
access-token policy for instance, is still verified by hand: break it, watch
the named test go red, revert, and report the red output in the pull request.
Widen `source_paths` when a module earns the runtime, never to make a score look
better.

A coverage percentage over the `store/` layer is **not evidence**. Those tests
execute the surrounding Python while asserting only the shape of the SQL, so
coverage reads high while the predicate stays unverified. Only a behavioural
test, or a killed mutant, says anything about the query.

## Contribution boundaries

- Keep product code, public docs, tests, fixtures, and examples here.
- Do not add credentials, host inventory, incident runbooks, or internal plans.
  Those live in the private ops repository; see `docs/repo-boundary.md`.
- Prefer focused tests before implementation.
- Run `pytest tests/ -q`, `ruff check .`, and `ruff format --check .`.

## Internationalization

Flask-Babel/gettext provides request-local presentation languages. See
[internationalization](internationalization.md) for fallback and catalog rules.
