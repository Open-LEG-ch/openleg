# Data Pipeline

OpenLEG combines public Swiss energy datasets into municipality read models and
API responses. Public website routes in this repository render ranking and
profile pages from those APIs. The pipeline is deterministic and safe to run
against an empty development database.

## Sources

- BFE Anlagenregister: installed PV capacity by municipality and year.
- BFE Sonnendach: estimated municipal roof solar potential.
- BFS: municipality identifiers, population, canton, density, and comparison
  groups.
- ElCom: electricity tariff data used by public API and calculator flows.
- Energie Reporter: municipality energy transition indicators.

## Refresh public municipality data

`POST /api/cron/refresh-public-data` requires `X-Cron-Secret`. It refreshes the
tenant's `kanton_code` by default. Pass a Swiss canton code explicitly to refresh
another canton, for example `?canton=OW`. Unknown codes return HTTP 400 before
fetching or saving data.

The fetchers discover resources through the municipal datasets on
opendata.swiss. If the metadata request fails, they use the publisher's fixed
delivery URL. A failed delivery or incompatible schema reports `fetch_failed`;
it does not replace existing data with an empty delivery.

- [Energie Reporter resource](https://opendata.swiss/de/dataset/energie-reporter/resource/6a07d309-6a8e-41c0-842e-66dff203edd3):
  read `energyreporter_municipality_latest.csv` from the current ZIP, excluding
  canton, national, and historical series. Convert the published solar, electric
  car, and renewable heating fractions to percentages. Keep installed PV capacity
  in kWp and annual energy in MWh. Downloads stop above 5 MiB; archives allow at
  most 100 members, 20 MiB expanded in total, and a 10 MiB municipal CSV.
  Data attribution: [Energie Reporter](https://www.energiereporter.ch/), geoimpact,
  and EnergieSchweiz.
- [BFE municipal solar potential](https://opendata.swiss/de/dataset/solarenergiepotenziale-der-schweizer-gemeinden):
  use scenario 1, roofs only, and convert annual GWh to kWh. This dataset supplies
  generation potential. It supplies no installed capacity, roof area, or
  utilization percentage; those fields remain unknown in the parsed result.

Legacy semicolon CSV deliveries remain supported. Upstream requests have timeouts
and failures use safe log messages without response bodies or exception text.

## Main Paths

- `public_data.py` fetches ElCom, Energie Reporter, and Sonnendach data.
- `scripts/load_pv_data.py` loads PV snapshots and the 10 year PV panel.
- `database.py` exposes the public data stores and idempotent schema setup.
- `pv_ranking.py` computes utilization, peer comparisons, progress, and target
  guidance.
- `api_public.py` exposes selected public read models.

The municipality API list sorts known `leg_value_gap_chf` values in ascending
order when requested. Rankings and the directory put the largest gaps first.
Missing values sort last so known gaps appear first in limited results.

Municipality profile responses, including rankings and search, expose
`leg_value_gap_chf` and `leg_value_gap_stale`. Refresh and calculators select
the first row whose category starts with `H4` and whose grid fee and total
are positive and finite. The base refresh consumed the ElCom response in
`ORDER BY ?operator ?category` order. Refresh keeps that order and reads back
the final values for rows written in the refresh transaction. A PostgreSQL
transaction-scoped advisory lock serializes refreshes for the same BFS number.
Tariff writes and the profile estimate commit together. If multiple writes
target the same row, the last write supplies its values at the first
occurrence's position. Without usable inputs from that write, refresh marks
the last estimate stale.

The base reads took the first H4 in `get_elcom_tariffs` order. For a specified
year the query uses `ORDER BY category`. Across years it uses
`ORDER BY year DESC, category`. Neither query specifies an operator tie-break.
Reads keep this order and skip unusable H4 rows.

At 40% grid fee reduction and 4,500 kWh per year, a small positive fee can
produce an annual estimate that rounds to CHF 0. Refresh records usable H4
provenance for such zeros when it writes them. The old `elcom` flag indicated
receipt of any tariff category, so zeros without write-time H4 provenance
read as `null` and stale writes clear them. Freshness is `null` on profiles
that predate the stale flag. The profile page uses the selected tariff for
its configured year. The pilot page selects the latest usable tariff across
years. Both show the live projection and breakdown when a usable tariff
exists. A retained stale estimate takes precedence, with a stale label and
the breakdown hidden. The profile cache keys its context by the committed
profile's timestamp, saved amount, and stale state so a late cache write
cannot replace the context for a newer refresh.

Canton refresh processes the union of Energie Reporter discoveries, saved
profiles in the requested canton, and the seed list for Zurich. A failed
profile write appears in `errors` as `profile_write_failed` and is excluded
from the refreshed count. Refresh rolls back its tariff writes and marks the
retained estimate stale while still holding the municipality lock.

## Public data review

Parsed deliveries pass a plausibility check before the app publishes them.
ElCom compares records by operator and category with the most recent stored year
at or before the requested year. Normal refresh and ElCom backfill use the same
gate. Energie Reporter checks the requested canton's published municipalities.
Sonnendach checks the national delivery. Before a standalone refresh publishes a
municipality row, it checks the same canton delivery for Energie Reporter and
the same national delivery for Sonnendach. A first ElCom delivery must have a
numeric total on every tariff. Range and forecast coverage checks also apply
on the first load. Change and count checks use the published baseline. A blank
Energie Reporter measurement in a required field holds the delivery if the
published measurement had a value.

Set the following environment variables to tune the defaults. The app also
accepts the same keys in its Flask config. A value must be finite and nonnegative.
The gate holds a batch when a change or loss **exceeds** its threshold.

| Source | Settings and defaults | Basis |
| --- | --- | --- |
| ElCom / LINDAS | `PUBLIC_DATA_ELCOM_CHANGE_PCT=40`, `PUBLIC_DATA_ELCOM_COMPONENT_MIN_RP_KWH=10`, `PUBLIC_DATA_ELCOM_DROP_PCT=30` | Annual prices can move by tens of percent. Compare component and total prices in Rp./kWh. Ignore changes of up to 2 Rp./kWh in the total, municipal fee and levy, and up to 10 Rp./kWh in energy and grid components. The absolute floors avoid flagging small bases and allow swings in one component. Count distinct operator/category rows so duplicates cannot hide a short delivery. The 30% allowance leaves room for operator and product changes. |
| Energie Reporter | `PUBLIC_DATA_REPORTER_SHARE_POINTS=15`, `PUBLIC_DATA_REPORTER_CHANGE_PCT=50`, `PUBLIC_DATA_REPORTER_DROP_PCT=10` | Solar use, EV and renewable heating shares move gradually. Compare them in percentage points and require values between 0 and 100. Annual electricity consumption and renewable production are in MWh. Installed PV is in kWp. A 50% change warrants review once the absolute change exceeds 100 MWh or 100 kWp, which allows for small municipalities and new installations. Missing more than 10% of published municipality IDs in a canton suggests a partial load. |
| Sonnendach | `PUBLIC_DATA_SONNENDACH_CHANGE_PCT=25`, `PUBLIC_DATA_SONNENDACH_DROP_PCT=10` | Roof area and annual energy potential are modelled stocks. They generally change with a new model, a boundary change, or building stock. Use absolute floors of 1,000 m², 10,000 kWh/year, 10 kWp and 10 percentage points for the fields a delivery provides. Losing more than 10% of published municipality IDs nationally warrants review. |
| MeteoSwiss solar forecast | `PUBLIC_DATA_FORECAST_MAX_W_M2=1500`, `PUBLIC_DATA_FORECAST_MIN_HOURS=18`, `PUBLIC_DATA_FORECAST_INCOMPLETE_PCT=10` | Clouds and daylight can legitimately change forecasts from one run to the next. The parser requires nonnegative hourly radiation, and the gate checks the upper range and coverage. 1,500 W/m² gives headroom for high irradiance while catching unit errors. At least 90% of selected postal points need 18 distinct readings in the upcoming 24 hours. Hold if more than 10% of the previously published point IDs disappear. A few missing hours and points are expected. |

A held delivery stays in PostgreSQL with its parsed rows, timestamp, source,
scope and rule. Public reads keep the last published values. A held ElCom
refresh marks the retained LEG value-gap estimate stale. A forecast keeps its
previous Redis generation and its original expiration. Cron responses report
holds with their IDs. A new hold emits `PUBLIC_DATA_REFRESH_HELD` with source,
scope, rule and batch ID, and emails `ADMIN_EMAIL` through the configured SMTP
sender. Identical pending or discarded deliveries stay held even if the baseline
or thresholds change. A different delivery can still pass the checks and advance
the baseline. On an identical retry of a pending delivery, the app retries a
failed email until it succeeds or reaches three total attempts. It records each
outcome in PostgreSQL and logs failures as `PUBLIC_DATA_ALERT_FAILED`.

In **Ops Dashboard → Öffentliche Datenlieferungen**, download the held rows and
compare them with the source before deciding. The forms require an admin browser
session and CSRF token. **Freigeben** publishes the held values if the comparison
baseline still matches. For forecasts, PostgreSQL records the operator's intent
before Redis publication. The release needs a current forecast and the Redis
refresh lease. The next scheduled refresh resumes an interrupted release before
checking the refresh cooldown. If the forecast expired or the baseline moved
before publication, the refresh clears the intent. **Verwerfen** clears the held
rows and preserves the published values. It is unavailable while a forecast
release intent is unresolved. Both decisions clear the staging payload and record the decision time and
credential fingerprint. The shared admin credential identifies the credential
used for review. A partial approval publishes the delivered rows and retains
older rows for the omitted identifiers.

## PV Import

Run from a configured development environment:

```bash
python scripts/load_pv_data.py
```

Expected effects:

- upsert municipality PV profile fields
- upsert 10 year PV panel rows
- keep unrelated municipality profile fields intact
- allow repeated imports without duplicate records

## SDAT Retrieval (Swisseldex Datahub)

`sdat_datahub.py` fetches the SDAT files a VNB drops into our Datahub outbox at
`ftpes://datahub.swisseldex.ch` (FTP with explicit TLS). It only retrieves
files; parsing and ingestion belong to `sdat_e66.py` and `store/metering.py`,
documented in the sections below.

Set the credentials in `.env` first (template: `.env.example`):

```ini
SWISSELDEX_FTPS_USER=
SWISSELDEX_FTPS_PASSWORD=
SWISSELDEX_FTPS_REMOTE_DIR=/
SWISSELDEX_SDAT_DIR=data/sdat
```

FTPS always verifies the server certificate and hostname on the control and
data channels. It uses the system trust store by default. To configure a
private CA for the Datahub, set `SWISSELDEX_FTPS_CA_BUNDLE` to the path of its
PEM bundle.
Remove `SWISSELDEX_FTPS_VERIFY_TLS` from existing deployments. Legacy values
that disabled verification now cause a configuration error. Legacy true
values are accepted for compatibility.

Run manually:

```bash
python scripts/fetch_sdat.py --list          # zeigt nur an, was geladen würde
python scripts/fetch_sdat.py                 # lädt alle neuen Dateien
python scripts/fetch_sdat.py --recursive     # auch Unterverzeichnisse
python scripts/fetch_sdat.py --since-days 7  # nur die letzte Woche
```

Behaviour worth knowing:

- Downloads land in `SWISSELDEX_SDAT_DIR` (default `data/sdat`, gitignored
  because the files hold real citizen metering data).
- Files already present locally are skipped, so repeated runs are cheap.
  `--force` re-downloads them.
- Transfers are atomic: a failed download leaves no partial file behind.
- Remote files stay on the Datahub unless you pass `--delete-remote`.
- The connector resumes the control-channel TLS session on the data channel,
  which managed FTPS endpoints usually require.

### Container upgrade permissions

The container runs as UID/GID `10001`. The image gives that user write access
to `/data` and the default SDAT directory `/app/data/sdat`. Mounting an existing
volume or bind mount hides the image's ownership at that path. Existing
root-owned SDAT files and tenant directories need an ownership update before
the service can write to them.

For the repository's `docker-compose.yml`, stop the application and build the
new image, then update its dedicated `flask_data` volume with a one-off root
container:

```bash
docker compose stop flask
docker compose build flask
docker compose run --rm --no-deps --user 0:0 --entrypoint sh flask \
  -c 'chown -R 10001:10001 /data && chmod -R u+rwX /data'
```

Check write access as the image's service user, then start the application:

```bash
docker compose run --rm --no-deps --entrypoint sh flask \
  -c 'test "$(id -u)" = 10001 && probe=$(mktemp -d /data/.openleg-permissions.XXXXXX) && rmdir "$probe"'
docker compose up -d flask
```

These commands update only the application data volume mounted at `/data`.
For a bind mount or another `SWISSELDEX_SDAT_DIR`, apply the ownership and owner
write permissions to that data root and its existing tenant directories.
The application source stays owned by root. The normal service runs as UID
`10001`.

### E66 party configuration

Before enabling or resuming scheduled imports after upgrading, confirm the VNB
sender EICs and the operator's receiver EIC from an authorised delivery
([issue #751](https://github.com/Open-LEG-ch/openleg/issues/751)). Set the receiver
in `SDAT_E66_RECEIVER_EIC` for both the application and the manual CLI. In
**Admin → Ops → SDAT-Import**, save one or more expected sender EICs for each
territory, including territories that only use manual imports. Saving an empty
list blocks E66 imports for that territory.

The sender form posts to `POST /admin/sdat-schedules/<territory>/sender-eics`.
It requires an admin browser session and its CSRF token. Each validated
replacement appends the set, timestamp and authenticated session identifier to
`sdat_e66_sender_changes`. The audit identifies which session made the change.
The admin login uses a shared credential.
EICs use the 16-character [ENTSO-E checksum](https://eepublicdownloads.entsoe.eu/clean-documents/EDI/Library/cim_based/EIC_Data_Exchange_IG_v1.2.pdf#page=21).

All E66 writers compare the declared parties with these settings. Missing or
invalid configuration produces `config_invalid`. A mismatch produces
`eic_rejected` and identifies the sender or receiver in the reason code. Both
outcomes leave readings and any previous successful ledger row untouched. The
`sdat_e66_rejections` ledger stores the territory when scoped, document ID,
content digest, status, reason and timestamp. This check compares identifiers
against trusted configuration. Keep using authenticated delivery channels.

### Scheduled fetch and import

The application can run the same fetch and import path once a day per tenant.
Configure it through the admin-only interface:

```bash
curl -X PUT https://example.openleg.ch/admin/sdat-schedules/dietikon \
  -H "X-Admin-Token: $ADMIN_TOKEN" -H 'Content-Type: application/json' \
  -d '{"enabled":true,"timezone":"Europe/Zurich","local_time":"02:30","max_attempts":3,"retry_seconds":30}'
curl https://example.openleg.ch/admin/sdat-schedules \
  -H "X-Admin-Token: $ADMIN_TOKEN"
```

Call `POST /api/cron/import-sdat` regularly with `X-Cron-Secret`. The endpoint
checks each enabled tenant against its local wall clock. A day is marked as run
by its local calendar date, so the repeated autumn hour runs once. A time in the
missing spring hour runs on the first cron tick after the clock jump.

The job downloads into `SWISSELDEX_SDAT_DIR/<territory>` unless `local_dir` is
set to another relative directory below `SWISSELDEX_SDAT_DIR`. Absolute paths
and parent traversal are rejected. It
then runs `sdat_import.import_paths`, the import behind `scripts/import_sdat.py`,
with the schedule's territory. It reads structured counts and error codes.
A PostgreSQL advisory lock prevents two application processes from running the
same tenant concurrently. Configure the external
cron at least as often as the precision needed for `local_time`, for example
every five minutes.

Each transient fetch or import failure retries at most `max_attempts` times.
Backoff starts at `retry_seconds`, doubles, and never exceeds five minutes.
The Ops dashboard and the schedule JSON show the latest counts, last success,
last failure, and a safe error code. They never include credentials, file
contents, metering point IDs, or exception text.

Recovery by error code:

| Code | Action |
| --- | --- |
| `fetch_failed` | Check Datahub reachability, TLS settings, and credentials, then trigger the cron endpoint again. |
| `config_invalid` | The Datahub configuration cannot be used, so the run stops without retrying. Check that the Datahub credentials are set, remove `SWISSELDEX_FTPS_VERIFY_TLS`, and make sure the PEM file in `SWISSELDEX_FTPS_CA_BUNDLE`, if set, exists, is readable and contains certificates. Then trigger a manual run. Files downloaded before the failure stay in place and are imported by that run. |
| `fetch_partial_failure` | Keep the remote files in place, check connectivity and disk space, then retry. Existing downloads are skipped. |
| `import_failed` | Run `scripts/import_sdat.py <local_dir> --dry-run`, correct the reported document or database problem, then retry. An unreadable import ledger also fails the run before any write; restore database access and retry without `--force`. |
| `config_invalid` | Set the sender EICs for the territory and a valid `SDAT_E66_RECEIVER_EIC`, then rerun. The scheduler stops after one attempt. |
| `eic_rejected` | Check the recorded reason and verify the delivery with the VNB. The scheduler stops after one attempt. |
| `territory_binding_failed` | Check the LEG and masked point in the worker log. Verify the administrator's territory and retry the delivery. |
| `ledger_territory_conflict` | Verify the delivery with the VNB. The document ID is already recorded for another territory. The file stays unpacked. |
| `ledger_party_conflict` | The sender and receiver EICs of a verified document ID must stay the same. A different sender must deliver under a new document ID. |
| `import_report_unavailable` | Recorded only by releases that read the import command's printed summary. Current releases no longer produce it; retry after deploying a current release. |

Disabling a schedule stops future due runs without deleting files or history.
After fixing a failure, invoke
`POST /admin/sdat-schedules/<territory>/run` with the admin token. This explicit,
tenant-scoped path permits same-day recovery; the automatic cron still runs at
most once per local day. Ledger replay prevents duplicate documents and
readings. Do not use `--force` for routine recovery.

### SDAT replies

Where OpenLEG is the responsible SDAT receiver, it owes the sender a reply
(SDAT-CH Annex 1):

- a 313 Model Error Report for a structurally invalid message whose header can
  be read;
- a 312 Acknowledgement of Acceptance for an accepted message whose sender
  requested one;
- nothing for an accepted message without such a request.

Two limits apply today. No schema validation runs yet, so a 313 is recorded
only when the E66 parser itself rejects or cannot read a file. Detecting a 312
request is deferred to the renderer follow-up, so current imports never record
a 312.

A delivery whose envelope or header cannot be read goes to the manual
syntax-error process, since the sender cannot be identified from it. This
covers XML files the importer skips because they are cut off before their
type, and `.xml.gz` files that cannot be unpacked. Non-XML files get no reply.
Such a case is identified by the SHA-256 of the file as stored, so a second
download of the same file adds no row.

A reply is due one working day after receipt: at the same local time on the
next working day at OpenLEG's seat, not at the end of that day. A file
received on a weekend or holiday is due at the end of the next working day.
Receipt time is the file's modification time in the download directory.

`OPENLEG_SDAT_REPLY_EXCHANGES` lists the exchanges OpenLEG answers as
`RECEIVER_EIC:DOCUMENT_TYPE` pairs. While it is empty, the import records no
replies. Each scheduled import records owed replies in `sdat_replies`, keyed by
territory, original sender, original document ID and reply type, so a replayed
file adds no second reply. A fault on one file is logged by error type and the
rest of the batch is still recorded. The deadline skips weekends and the dates
in `OPENLEG_SDAT_REPLY_HOLIDAYS`.

`POST /api/cron/import-sdat` then sends pending and failed replies to
`OPENLEG_SDAT_REPLY_DIR` (default `/out`) on the Datahub FTPES channel. Each
reply is uploaded under a `.part` name. Before the rename to the final name, the
reply is marked `publishing`. From then on it is never uploaded again, and the
sender moves it only to `sent`: when the rename succeeds, or when a later run
lists the final file as a regular file. If the rename fails, or a later listing
does not show the file or is unclear, the reply stays `publishing` with the
error type in `last_error` (`publish_unconfirmed` when the file is absent).
Absence proves nothing here: the receiver may already have taken the file, or
a rename from a lost connection may still arrive. A file counts as present or
absent only from a successful listing of the reply directory. MLSD is sent
without `OPTS MLST`; an MLSD entry with the reply's name that is not typed as a
regular file, or has no type, leaves the answer unknown. NLST is used only when
the server does not implement MLSD. It shows no file types, so a matching name
leaves the answer unknown and only a missing name counts as absent. Any error,
including `550`, also leaves the answer unknown: a pending reply is marked
failed without an upload, and a `publishing` reply stays `publishing`. One send pass runs at a time: it holds a PostgreSQL advisory lock
and does every ledger change on the connection that holds it, so it needs no
second pooled connection. A run that cannot take the lock does nothing and
reports `busy`. A connection that may still hold the lock after an error is
closed instead of returned to the pool. Every state change also checks the
state the pass read, so a reply that changed in the meantime is skipped
instead of renamed. The reply XML renderer is not configured yet, so
replies stay pending and the cron response reports `renderer_unavailable`.

`GET /admin/ops` returns `sdat_replies` with counts of pending, publishing,
sent, failed, manual and overdue replies, plus the oldest overdue ones. Its
`needs_attention` count and list show `publishing` replies with a `last_error`,
due or not. Handle overdue `manual` syntax-error rows through the syntax-error
process with the sender. Each pass reads two bounded batches: pending and failed replies by deadline,
and `publishing` replies least recently checked first. Rows that stay
`publishing` therefore never hold back a reply still to send.

A `needs_attention` row may still be delivered by the original attempt: an FTP
session that lost its connection can complete the rename later. Resending
before that is ruled out can deliver the reply twice. For such a row, in this
order:

1. Ask the Datahub/Swisseldex operator to confirm that no session from the
   original attempt can still complete the rename, or wait until the FTP
   server confirms that no such session remains.
2. List the reply directory again and ask the receiver whether a receipt for
   the reply exists.
3. Only then update the row. There is no admin action for this yet, so the
   operator changes it in the database: to `sent` with `remote_name` and
   `sent_at` when the reply arrived. When it did not, resend it by hand and,
   once the resent file is confirmed, set it to `sent` with that file's name
   and delivery time. Use `manual` only for a row that still needs an
   operator, since overdue `manual` rows keep counting as owed.

## SDAT Metering Data

Citizen smart meter data is a separate pipeline from the public open data
above. It never reaches the public API and never leaves the LEG.

The VNB delivers load curves as ebIX SDAT XML. Two document types arrive in the
same directory:

- **E66** (`ValidatedMeteredData_16`): validated 15-minute values per metering
  point. This is the source for LEG billing.
- **E31** (`AggregatedMeteredData_13`): aggregates at LEG level, without a
  metering point. The import skips them.

`sdat_e66.py` parses one document into rows, `store/metering.py` stores them,
and `billing_readings.py` turns a period into frames for `billing_engine.py`.

### Canonical tables

| Table | Holds |
| --- | --- |
| `metering_points` | One row per metering point, with the mapping to an OpenLEG `building_id` and `community_id` |
| `metering_point_readings` | One row per (point, direction, interval, source territory) |
| `sdat_imports` | File ledger, one row per imported document |

`metering_point_readings` is the canonical readings table. The older
`meter_readings` table belongs to the manual `/meter-upload` path and is keyed
on `building_id`, not on a metering point. The two are not interchangeable.

### Structure of an E66 file

One block per combination of metering point, direction, and product channel.
Each pair of metering point and direction carries three channels:

| Product code | Channel | Column |
| --- | --- | --- |
| `8716867000030` (ebIXCode) | Total energy | `total_kwh` |
| `2404050010124` (VSENationalCode) | Grid share | `grid_kwh` |
| `2404050010123` (VSENationalCode) | LEG share | `community_kwh` |

`total = grid + community` holds. The LEG channel balances across the
community: what production points feed into the LEG, consumption points draw
from it. Billing requires these source totals to balance exactly.

Observations carry no timestamp of their own. It follows from the interval
start of the block plus `(Sequence - 1) * resolution` and marks the **start**
of the interval. Everything is UTC, hence `TIMESTAMPTZ`.

A delivery to the LEG representative carries business reason `C40`, and its
blocks have a 15-minute resolution
([VSE SDAT-CH 2025 V2 §1.12.3, p. 53](https://www.strom.ch/de/media/13628/download#page=53)).
The parser refuses a `C40` document with any other resolution, such as
`5 MIN`, `60 MIN` or `1 HOUR`, as `SDAT E66: Ungültiges Dateiformat.`. It does
not check resolutions for other business reasons. A resolution of zero or less
is refused for every document. Both checks cover every block, including one the
parser would otherwise skip, such as a block with an unknown product code. A
block without a resolution, or with a unit other than `MIN` or `HOUR`, is still
skipped with a warning, since VSE marks `Resolution` as optional (`[0..1]`).

### Ownership mapping

Billing is participant-based, not point-based. A metering point is billable
only when it carries both a `building_id` and a `community_id`, and when the
matching `community_members` row has `status = 'confirmed'`. One member can own
several points, for example a separate production meter, and one point can
carry both directions. Participants are therefore keyed on `building_id`.

An unmapped point or an unconfirmed member is a hard error, never a silent
skip: billing a period while a participant is missing would spread that
participant's share across everyone else.

Billing also checks imported, unassigned points before it builds a draft. It
derives the relevant public VNB LEG identifiers from in-period readings of
points already assigned to the requested OpenLEG community, then reports only
the unassigned metering point IDs in that VNB scope. It returns no readings or
participant details and returns no identifiers from another VNB LEG scope.

### Declared directions

`metering_points.expected_directions` declares which series a point is expected
to deliver: `consumption`, `production`, or both, stored as a canonical array
in that order. Billing reads the declaration through
`get_community_metering_points` and treats a point without it as a hard error,
because a missing series cannot otherwise be told apart from an absent meter.

The operator declares the directions in the participant list CSV, in the
optional `expected_directions` column, pipe-separated
(`consumption|production`). `scripts/import_metering_points.py` canonicalizes
the values, rejects unknown ones, and never blanks a stored declaration with an
empty field.

Points registered before the column existed carry NULL. Those legacy points
must be enriched through the participant list before billing, because the
billing gate refuses a point whose declaration is missing.

### Units and directions

Volumes are kWh throughout. The readings table carries no unit column, so the
unit gate sits at the parse boundary: a document whose `MeasureUnit` is not
`KWH` is a hard parse error and never reaches storage. `direction` is
constrained to `consumption` or `production` and is part of the readings key,
because one physical point can be both at the same instant. The full key is
therefore `(metering_point_id, direction, measured_at)`.

The VNB split into `grid_kwh` and `community_kwh` is authoritative, and it is
what the line items carry: a member's charge is the `community_kwh` their own
VNB statement shows. The billing engine reallocates totals only as an audit
calculation, reported under `engine_audit` and never billed. A missing VNB split
blocks the draft period.

Consumer and producer community totals must balance exactly before any display
or line-quantity rounding. A nonzero difference stops billing, including one
smaller than the six-decimal display precision. There is no allowance or
operator exception, and producer quantities are never rescaled or redistributed.
Zero/zero energy remains valid. The delivered figures and independent model
allocation remain visible in the reconciliation and `engine_audit`.

New calculated-values JSON deliveries must be exact multiples of 0.000001 kWh
after Wh conversion. Finer values fail ingestion with
`unsupported_quantity_precision`, without rounding. See the
[JSON precision contract](vnb-exchange.md#json-calculated-values-precision).

With a database, the runner fetches the accepted calculated delivery before
checking the allocation balance. Its accepted split supplies both consumer
charges and producer credits. A balanced accepted correction can therefore
replace an unequal imported E66 split. The imported rows still supply physical
readings and must pass completeness, ownership and provenance checks; source
identity and physical equality are checked against the accepted delivery.

An accepted, certified `e66/1` delivery without a battery is priced from its
source decimals for both proportional and einfach models. Precision compatibility
alone does not authorize unequal totals. Approval rechecks the exact source
quantities, certificate and independent engine audit. Genuine main drafts that
lack newer audit fields remain compatible; present audit fields must match.
Historic proposal drafts with unequal source quantities cannot be approved.
A draft carrying an obsolete non-null allowance or release record must be prepared again;
its free-text reason must not reach invoice provenance.

For certified source pricing, the reconciliation's `difference_kwh` fields
report the source/model gap. Its `engine_audit` comes from the independent
engine allocation and has zero differences. The other billing path reports
the source/model gap in `engine_audit` beside the billed quantities. The
workspace labels certified source drafts accordingly; approval validates the
source rather than requiring the model to reproduce its rounded quantities.

A period with a Quartierakku requires the accepted VNB split to equal the engine
allocation at six decimals for every interval, participant and direction.
Period totals cannot hide a transfer between solar and battery energy. A
mismatch stops billing with `vnb_allocation_mismatch` until attribution can
follow the billed split.

### Timezone semantics

`measured_at` is `TIMESTAMPTZ` and holds the interval **start** in UTC, because
the SDAT source is UTC and a naive local key would collide on the October DST
repeat. Periods are half-open, `[start, end)`, and are expressed in
`Europe/Zurich`. An inclusive end would bill the boundary interval twice.

The VNB anchors its reporting window to local midnight (22:00Z in summer,
23:00Z in winter). A five-day window is 480 quarter-hours only outside the
switch: it holds 476 across the spring change and 484 across the autumn one,
because the local day loses or gains an hour. Never assume a fixed count.

### Delivery and corrections

Daily deliveries cover five days and overlap by four. A later file corrects an
earlier row from the same source territory. LEG and building reads take the
latest eligible row per interval. New and corrected readings use the write
statement's timestamp to establish precedence, including inside transactions
that started before another import.

Scheduled E66 readings retain the schedule's territory. The calculated E66
endpoint records the authenticated territory on the readings and in the import
ledger in the same transaction. Readings staged before
a point has a LEG assignment become eligible when the LEG administrator's
territory matches. A different assignment leaves the rows in storage for
operators and logs the LEG, masked point and number of withheld readings.
Operators can inspect the original rows by source territory and document ID.
A CLI replay with `--force` keeps any prior scoped admission. For a scoped
delivery, it refreshes the reading timestamps, so the replay takes precedence
over an overlapping unscoped series. The report still classifies each reading by
its values: a changed value is a correction, a new source document alone is a
source update, and an identical reading is unchanged.

Register writes that specify a LEG require its administrator to have a
territory. The schema upgrade fills missing administrator territories when the
building's BFS number maps through the municipality register to a configured
territory, including LEGs without meters. The CSV command exits with an error
if the registry refuses the batch. Other unresolved assignments still block
scheduled deliveries.

Startup recovers ledger territories from accepted calculated E66 evidence and
copies older ledger admissions without a content hash to readings in batches.
A scheduled admission with a content hash scopes the readings written from
that file. Older rows sharing its document ID keep their original provenance
and stay out of LEG reads.

Live operator imports without an explicit territory record the point's LEG
territory at the time of the import. A later assignment cannot establish a
territory for staged or legacy readings. Rows without provenance remain
available for operator review. Archive restore can recover territory from
validated evidence or a legacy ledger admission. When the archive supplies
only a LEG, new rows are bound to that LEG. An identical existing row keeps
its binding. A new live document can replace a restored row and release its
archive binding, while a replay of the same document preserves the binding.

Startup checks the catalog before changing metering tables. It takes an
exclusive advisory lock before schema changes, and E66 imports take a shared
lock before touching the ledger or the reading tables. Startup retries lock
timeouts and releases the lock during the concurrent interval index build.

`Condition` flags individual values but does not reliably predict corrections.
Do not rely on it.

### Withdrawal of calculated VNB evidence

The separate `vnb-calculated-values/1` delivery ledger preserves the original
source bytes and validation result. An authorized operator withdraws an accepted
delivery with `POST /admin/vnb-calculated-values/{territory}/{delivery_id}/withdrawals`,
using `X-Admin-Token`, an `Idempotency-Key` of 1-128 ASCII letters, digits, dots,
underscores or hyphens, and a JSON body such as:

```json
{"reason": "VNB withdrawal reference SYNTHETIC-123; corrected delivery follows"}
```

The command records the authenticated principal as `admin-token`; it does not
identify the person holding that credential. It appends the operator's reason,
source ID and request fingerprint, and never rewrites or deletes the delivery.
An identical command retry returns the original event. Changed input under the
same key conflicts. The request path bounds the tenant; a body field cannot
change that scope.

Delivery `status` remains its original validation result. `lifecycle_state`
shows whether accepted evidence is `current` or `withdrawn`. Reimporting the
original file is a replay and cannot reactivate withdrawn evidence.

Withdrawal invalidates dependent drafts, preserving their input snapshots and
line items. A preparation saved after withdrawal is retained as an invalidated
version and does not reserve the live window. Once corrected evidence passes the normal import and billing gates,
the runner may create a new draft for the same window. Only one non-invalidated
period can occupy that window. Approval rechecks the current evidence fingerprint
under the community lock, including when an older preparation finishes late.

Until corrected evidence arrives, billing fails closed. Issued periods and
invoice snapshots remain unchanged. An operator must review their existing
cancellation/correction workflow. Withdrawal and approval serialize: the first
committed operation determines whether the draft is invalidated or the issued
snapshot survives. This endpoint does not interpret E66 cancellation messages;
the E66 adapter remains tracked in #685.

### Data quality policy

`billing_readings.load_period_frames` refuses a period and reports every defect
it found, rather than the first, so one pass fixes a period:

- a point with no building, or a member who is not confirmed
- readings from a point that is not billable in this community
- a duplicated (point, direction, interval)
- a gap in a series that is otherwise present
- a timestamp off the quarter-hour grid
- a negative volume on any channel
- a resolution other than 15 minutes

A member with no production meter is not a gap. That participant simply has a
zero production column, which the engine needs in order to emit credits.

### Draft billing policy

`billing_runner.run_billing_period` is the production seam. The cron asks it to
process the previous complete `Europe/Zurich` calendar month. It creates only a
draft and applies these fail-closed rules:

- one explicit `billing_tariffs` row must cover the complete period
- internal and grid prices, network level, and distribution model are copied
  onto the draft; public H4 data and zero defaults are never substitutes
- incomplete readings, an unbalanced VNB delivery, or billed quantities that
  depart from the VNB reference persist nothing
- only one current period may occupy `(community_id, period_start, period_end)`;
  invalidated draft versions remain available for audit
- identical input fingerprints are retry no-ops; changed inputs require review
- the cron counts work only after `save_billing_period` returns a committed ID

The fingerprint covers the complete period provenance, canonical production and
consumption frames, participant IDs, VNB reference, tariff, generated summary,
and reconciliation. Its public runner contract pins a stable SHA-256 vector, so
removing any of those inputs is observable before an immutable draft is reused.

Invoice issuance uses the explicit approval path and frozen billing policy.
Withdrawal makes source evidence ineligible for new approval.

### Rounded E66 allocation evidence

For the proportional model without a battery, accepted E66 source quantities
can supply invoice quantities under `vnb-proportional-e66-rounding/1`. The
independent model result and its actual differences remain in reconciliation.
The audit uses exact rational half-open rounding cells for every quarter hour,
participant and direction across all three source channels. It must find a
common proportional allocation consistent with those cells; a monthly total
or a fixed energy tolerance cannot substitute for that proof. The bounded
search refuses unresolved boundaries.

Physical reading frames must match the accepted source at the existing
six-decimal persistence precision. Consumer charges, producer credits and
settlement fees use the VNB quantities. Consumer and producer source totals
must balance exactly over the period. Unequal totals are refused; a model
precision certificate and the cash rounding line cannot absorb an energy
difference. Battery rounding remains subject to
the existing exact reconciliation gate. Legacy JSON evidence and drafts keep
their existing approval rules.

New periods under the `einfach` model without a battery can use
`vnb-einfach-e66-reported-total-witness/1`. This rule treats the reported total
channels as one exact rational witness. It applies the existing two-pass model
to the complete participant set, including producer-only participants with zero
consumption. The second pass runs only when the remaining production exceeds
0.001 kWh. Producer credits share the allocated sum in proportion to production.
Every total, local and residual channel must contain the witness in its exact
half-open rounding cell, including the lower boundary and excluding the upper.

The independent audit still uses the engine's floating-point arithmetic. At an
exact remainder of 0.001 kWh, binary rounding can make that audit run the second
pass. The certificate uses the exact threshold. The audit records the resulting
difference, and the VNB source channels determine the prices.

A failed reported-total witness is `unresolved_vnb_einfach_rounding`, not proof
that the source is impossible. Another set of unrounded totals can explain a
valid delivery even when this bounded witness fails. Such deliveries remain
blocked for review. The rule neither changes the proportional certificate nor
supplies an accounting policy for unequal source totals.

Existing unmarked `einfach` periods retain their legacy exact calculation and
original fingerprint on retry. A matching retry returns the stored period
without repricing or adding a certificate. Changed inputs remain blocked.
New periods always require the new witness; legacy approval rules stay intact.

Approval reloads the current accepted source under the community lock. Even
older E66 drafts without a precision certificate must match its quantities
and independent model audit while retaining the legacy zero-gap rule. Removing
the marker cannot downgrade source verification. For the precision policy it
recomputes the certificate and independent model audit, checks the billed
quantities against the source, and retains tariff and dual-control checks.
Each invoice keeps its own participant differences and meter mapping, plus the
certificate digest. Full interval witnesses stay in the private draft.
Retries of issued periods return their stored snapshots.

This is an engineering compatibility policy for the supported source profile.
It does not establish the VNB's unrounded quantities or record legal approval.
Representative privacy-safe real E66 samples are still needed for field
validation.

### Billing cron diagnostics

The authenticated `POST /api/cron/process-billing` returns one safe `error` code
per failed community. Failed runs do not count as processed, and other
communities continue. The cron handler returns fixed codes and logs a failed
community's identifier without exception messages, metering identifiers or source
contents. Discovery and draft-persistence storage failures also use safe messages.

| Code | Operator action |
| --- | --- |
| `billing_tariff_missing` | Configure an explicit tariff covering the complete billing window. |
| `vnb_evidence_missing` | Import and validate the VNB calculated-values delivery for that window. |
| `metering_readings_invalid` | Check meter ownership, expected channels, interval coverage and reading quality. |
| `vnb_allocation_mismatch` | Compare the VNB allocation with the independent calculation before retrying. |
| `billing_provenance_missing` | Restore the source-document evidence for the readings. |
| `battery_configuration_invalid` | Check the battery participant, capacity and participant cost shares. |
| `billing_inputs_changed` | Review changed inputs against the existing immutable draft. |
| `billing_store_unavailable` | Restore database access before retrying. |
| `billing_run_failed` | Investigate the unclassified failure in a controlled environment. |

A failure may carry an optional `reason` beside the unchanged `error` code; the
only reason is `vnb_balancing_policy_required`, marking a `vnb_allocation_mismatch`
whose accepted source totals do not balance exactly. Obtain a corrected,
balanced VNB delivery before billing. Never adjust physical readings or absorb
the energy difference in a money adjustment.

Unknown error codes use `billing_run_failed`. The existing direct Python runner
retains its detailed exception for local diagnosis; do not publish that exception
or customer data when filing an issue.

### Running the import

```bash
python scripts/import_sdat.py data/<gemeinde> --dry-run
python scripts/import_sdat.py data/<gemeinde> --territory <territory>
python scripts/import_metering_points.py data/<gemeinde>/teilnehmer.csv
```

The import tracks settled documents in `sdat_imports`. The operator can use
`--force` to replay them and `--dry-run` to parse files without database access.

For each assigned point, the scheduled import follows
`metering_points.community_id` to the LEG and uses `buildings.city_id` on the
LEG's `admin_building_id` as its territory. An assignment outside the scheduled
territory, including an assignment whose LEG territory cannot be resolved,
rejects the entire file. The job records the failure in `sdat_ingestion_runs`
and leaves the file in place. Unknown points get stubs, and points without a
LEG assignment can stage readings for later onboarding.

For a manual import, pass `--territory` to check the configured sender for that
territory and stage readings for unknown or unassigned points. Without a flag,
a replay uses its existing ledger territory. A new import without a flag
requires a stored LEG territory for every declared point and checks the sender
against every affected territory. This supports an operator delivery spanning
multiple territories when each one expects the sender.

Readings, any new point stubs, and the successful import ledger row commit in
one transaction per file. A database failure rolls them back together.

### Skipping what is already imported

`get_sdat_import_index` loads scoped admissions once per run. An exact copy of
XML previously admitted with the party check can skip parsing and point locks
after matching the admitted parties against current configuration. Files with
different bytes, a different scope or only a legacy ledger row are parsed and
checked under the document and point locks before any write or successful skip.
A recorded admission for a different territory blocks the file. If the head
itself is unreadable, the import reports the file as failed and leaves it in place.

A failed ledger read is not an empty ledger. The reading upsert does not check
which document is newer, so an older delivery imported again without its
correction in the same run overwrites the corrected values. If
`get_sdat_import_index` fails, a live import without `--force` therefore stops
before the first file: it writes no readings and no ledger rows and packs
nothing. The command prints `Fehler: Import-Ledger nicht lesbar, keine Datei
importiert.` and exits with 1. Scheduled ingestion records `import_failed` and
retries within its attempt budget. An empty ledger that was read successfully
still processes every delivery. `--force` skips the bulk ledger read, and
`--dry-run` never touches the database.

Two consequences worth knowing:

- The run reports skipped files separately (`N bereits importiert`), so a run
  that does almost nothing still says what it saw.
- File names are reporting metadata, never identity. Two documents with the
  same file name are distinguished by their document ids.

### Disk use after the import

Once a document's rows are in the database, the import packs its XML back into
`<name>.xml.gz` and removes the plain file. SDAT XML is highly repetitive, so
this costs around a tenth of the space. The unpacked files are the bulk of
`data/` and nothing reads them again after the import.

A file is packed once it is settled:

- an E66 whose rows the run just wrote
- an admitted E66 that passes the current party check
- an E31 sibling, which the import skips by design and which arrives with every
  delivery

A dry run, a parse failure, and a file that is neither E66 nor E31 leave the
file plain. A failed parse or an unrecognised document may be a delivery problem
someone has to read, and that file is the only local copy of it. "Not an E66" is
therefore not treated as "an E31": the importer tests for E31 explicitly.

The archive is written to the import's own uniquely named `.part` file and read
back before it is published without overwriting an existing archive, so two
imports packing the same file never share an unfinished archive. Only then is
the original deleted. A failed pack or name conflict costs disk space, never
data, and reports a warning without failing the run. `--no-compress` turns it
off.

The import reads `*.xml.gz` directly, so packing never hides a file from
the importer and `--force` still works afterwards. That is also why
`sdat_pipeline.sh` no longer unpacks the municipality directory: a settled file
stays packed. The importer can read it directly when needed.

A directory that predates packing holds plain, already imported XML. Those files
are packed once. An exact copy of a verified scoped admission can use the skip path.

Metering point IDs are personal data as soon as they link to the register.
Output and logs show only the last six digits. Real exports live under `data/`
and stay unversioned.

### Regression checks

```bash
pytest tests/test_sdat_e66.py tests/test_store_metering.py \
       tests/test_metering_schema.py tests/test_import_sdat_script.py \
       tests/test_import_sdat_compression.py tests/test_import_sdat_skip.py \
       tests/test_sdat_import.py tests/test_sdat_ingestion.py -q
```

## Public API Reads

The public API reads from normalized database helpers. It does not expose
citizen smart meter data.

Useful tables and helpers:

- `municipality_profiles`
- `municipality_pv_panel`
- `sonnendach_municipal`
- `elcom_tariffs`
- `get_pv_profiles`
- `get_municipality_pv_panel`
- `get_sonnendach_municipal`

## Regression Checks

Use:

```bash
pytest tests/test_pv_data.py tests/test_pv_panel_db.py tests/test_rangliste.py -q
pytest tests/test_api_public.py -q
```

Run the full gate before opening a PR:

```bash
pytest tests/ -q
ruff check .
ruff format --check .
```
