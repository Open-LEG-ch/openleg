# Private operational telemetry (#614, #617)

## Owner readings

Signed-in owners open `/dashboard/telemetry` from their dashboard. The page
shows their enrolled installations while their membership is confirmed and
their profile is verified. Explicit sample sharing remains available through
the API; this page shows the owner's installations only.

Each power, energy-counter, interval-energy and battery-state channel stays
separate. Sources are not added together and site consumption is not inferred.
The page shows the source and device, quality, observation time in Europe/Zurich
with its UTC offset, and age when the page was loaded. Use **Messwerte
aktualisieren** to reload. A measured night value of zero remains zero. Unknown
quality, missing timestamps and future clocks hide the numeric value.

Freshness uses the existing ingestion rule: at most twice the declared cadence,
with a 60-second minimum. Older values are labelled stale. A recent delivery of
an old reading prompts a source/time check; an overdue delivery prompts a
collector/connection check. Neither state establishes a device fault, blackout
or attack. Duplicate deliveries preserve the original receipt time. Buffered
older observations do not replace a newer source observation. Expired samples
are excluded before cleanup runs.

The page uses indexed lookups for each channel's latest observation and recent
receipt, without sorting the retained history. The query has a two-second
transaction-local limit and preserves any stricter database limit. A timeout
returns the private unavailable page; refreshing can retry once storage recovers.

The owner-readings, normalized device-fault and persistent-notices slices of #617 are implemented.
The shared power view below adds permission and coverage controls. Device-specific
fault mappings and an authorized hardware/user pilot remain open. #615 and
#621 still gate claims of hardware support. Telemetry remains separate from
validated VNB billing evidence.

This API accepts owner-authorized installation observations. It does not read
home devices, accept their credentials, or feed billing. Validated VNB ingestion
and the operator API remain separate. Hardware adapters and live dashboard
screens belong to #615–617.

The three trust boundaries are device to local collector, collector to the
owner's chosen OpenLEG host, and host to an authorized viewer. A read-only
collector does not make a device physically incapable of control. Operators
must restrict device access locally. OpenLEG exposes no scanner, register
operation, device proxy, arbitrary forwarding URL or command channel.

Cached public weather context appears after current readings and notices. See
[solar forecast context](solar-forecast-context.md) for source, coverage and cache
behavior. It computes no installation production or monetary recommendation.

## Shared power readings

Confirmed, verified members open `/leg/community/{community_id}/telemetry`
from their LEG dashboard, or `GET {base}/summary`. The view includes the
member's own sources and sources explicitly shared with that member whose
owner also has active neighbour-sharing consent. Administration confers no
extra access. Every request rechecks membership, verification, grants and
consent. Revocation takes effect on the next read; leaving and rejoining does
not restore removed grants.

Only authorized sources enter coverage counts. Private installation labels,
owner identifiers, credentials and notice acknowledgement state are excluded.
Source/device identifiers and individual power readings remain visible under
the grant; the view does not claim anonymity. A sum additionally requires at
least three distinct building profiles with measured, fresh readings and
recent delivery at exactly the same instant. Profiles do not establish
independent households. Smaller groups show their authorized individual
readings and withhold the sum.

Each power channel has its own sum. Multiple sources of one profile in the
same channel exclude that profile to avoid overlapping inverter/meter totals.
Different locations/directions remain separate. Unknown, stale and estimated
values are excluded. Different eligible observation times withhold the sum;
the view shows their earliest/latest times and exclusion counts. Missing
values never become zero. Actual measured zero is included. The view computes
no site consumption, energy balance, battery state average or billing amount.
It does not establish complete community coverage.

The shared query has a two-second transaction-local limit and a maximum of
200 authorized installations. Timeout or excess coverage returns unavailable,
never a partial successful sum. No derived view is persisted or cached;
responses use `no-store` and `no-referrer`. Existing source retention applies.

## Owner notices

The owner page and `GET {base}/{installation_id}/notices` show persisted
conditions for overdue collector delivery, missing channels, old source readings,
unknown quality/time and future source clocks. Here `{base}` is the installation
API path below. These states describe available readings; a missing delivery
does not establish that a collector is offline or that the installation failed.

The dashboard form or
`POST {base}/{installation_id}/notices/{notice_id}/acknowledge` accepts the
current integer `episode`. The API body is `{"episode": 1}` and requires the
owner session and its CSRF token. A confirmation postpones the action prompt for
one hour while the sample's freshness and quality remain visible. Retrying the
same confirmation during that hour does not extend it. A recovered condition
that returns starts a new episode; an old confirmation cannot silence it.

A recovery says readings are current only when that channel has a fresh reading
and recent delivery. If a condition disappears for another reason, including
raw-data expiry or a change to unknown quality, the page asks the owner to check
the current state. It does not claim recovery. Zero production at night and
fresh estimated values create no missing-reading notice.

Notice calculation uses a savepoint during ingestion. A calculation failure
leaves valid samples committed and a retry marker on the installation. The next
successful reconciliation clears the marker and requires a new confirmation for
any still-active condition from that uncertain span. This prevents an earlier
confirmation from hiding a recovery and subsequent incident missed during the
failure. Duplicate-only deliveries do not create a new retry marker.

Conditions are reconciled on new ingestion and owner reads. There is no
background monitor or external delivery. Only a verified owner with current
confirmed membership can read or acknowledge notices. Explicit sample sharing
and administrator roles confer no access to notice or acknowledgement state.

One state row per installation, condition and supported channel bounds storage.
Active rows remain until resolved or the installation is deleted. Resolved rows
expire after that installation's raw-data retention period; expiry is enforced
on reads and physical deletion uses the existing telemetry cleanup. Installation,
membership, profile and community deletion cascade notices.

## Device-reported faults

A local adapter can submit a normalized `device_fault` sample with unit `state`,
location `device`, direction `status` and value `1` (fault reported) or `0`
(no fault reported). It must map an explicit device indication using that
device's documented profile. A timeout, missing sample, night shutdown or
zero generation cannot supply this flag. Arbitrary vendor codes and free text
are rejected; device-specific mappings and hardware trials remain pending.

Fresh reports with known source time and measured quality create the separate
owner notice. Estimated fault states are rejected. Unknown quality/time, future
clocks and stale reports describe unavailable status instead. The page shows
the source, device, report time and freshness alongside the last report.

A fresh explicit zero clears the reported-fault notice, including after an
unavailable span while the notice history is retained. Repeated reads do not
extend that recovery's retention. This means the device
withdrew its report; it does not establish a physical diagnosis. Expiry or an
unavailable report changes the notice state without claiming fault clearance.
Acknowledgement, cooldown and new episodes use the same private owner controls.
Older buffered reports cannot override a newer observation. Fault flags are
retained as samples and notices, and are excluded from hourly numeric statistics.

## Enrollment and access

Use the existing authenticated dashboard session. Every management mutation
requires `X-CSRF-Token` containing that session's `dashboard_csrf_token`.
Do not put credentials in URLs, command arguments, access logs or tickets.

The base path is
`/api/telemetry/v1/communities/{community_id}/installations`.

| Method and suffix | Behavior |
|---|---|
| POST base | Enroll with `name`, `device_id`, `source_id`, `cadence_seconds`; optional retention settings below. Returns installation and a one-time `credential`. |
| GET base | List the owner's installations and sequence watermarks. |
| POST `/{id}/samples` | Ingestion with `Authorization: Bearer olt_…`; session not required. |
| GET `/{id}/samples` or `/{id}/export` | Private JSON samples, at most 1,000 ordered by sequence. Continue with `?after={next_after}` until an empty page. |
| GET `/{id}/aggregates` | Latest 1,000 hourly statistic groups, explicitly a bounded view. |
| POST `/{id}/revoke` | Disable ingestion; owner history remains accessible. |
| POST `/{id}/rotate` | Replace credential; returns new credential and persistent `highwater`. Old credential stops working. |
| POST `/{id}/share` or `/{id}/unshare` | JSON `{"viewer_building_id":"…"}`; explicit grant or revocation. |
| POST `/{id}/retention` | JSON with both `raw_retention_days` and `aggregate_retention_days`; shorter horizons clean immediately. |
| DELETE `/{id}` | Delete installation, samples, aggregates, credential and shares. |

Owners and viewers must remain verified, confirmed members of the same
community. Community administrators and neighbour consent have no implicit
access. A share permits samples, aggregates and exports; it never permits
management or ingestion. Revocation is checked on every subsequent request.
Removing a viewer's membership or changing its status away from confirmed
deletes their grants. Rejoining requires the owner to share again.
Previously downloaded copies cannot be recalled. Enrollment is capped at 20
installations per owner.

Credentials are hashed at rest and bind one installation and one community.
They cannot read telemetry or access the broader operator API. All telemetry
responses, including errors, have `Cache-Control: no-store` and
`Referrer-Policy: no-referrer`.

PostgreSQL stores telemetry audit records in `telemetry_audit_events`.
`TELEMETRY_ACCESS` rows cover reads, dashboard views, owner changes and ingestion.
Each row has a UTC decision time, action, allow or deny decision, reason code,
actor type and ID, installation and community IDs, and client IP. Collection
views use null for a scope that spans installations or communities. Denied
ingestion can name an unauthenticated installation. Community-scoped decisions
use `[unverified]` until storage verifies the community. Audit rows survive
installation deletion. They exclude credentials and measurements. The exercise
controls under `/sandbox/telemetry` use disposable data outside this audit scope.

The worker queues an ingestion allow for the first successful upload in an
installation's database rate-limit minute. Recording starts when a telemetry
handler starts processing. HTTPS redirects and HTTP rate-limit rejections
produce no telemetry audit record.

The Flask-Limiter backend counts API and dashboard decisions together. It
allows up to 60 allow details and 60 denial details per UTC minute across
sources. Redis shares both counters across workers. In-memory storage counts
per worker. The 61st allow records `TELEMETRY_ALLOW_BUDGET_EXHAUSTED`. The 61st
denial records `TELEMETRY_ACCESS_BUDGET_EXHAUSTED`. Both include the window
and cap in `budget_details`.

On the first decision of each kind in a new minute, the worker looks up the
previous counter. If the counter exceeded the cap and is still available, the
worker records `TELEMETRY_ALLOWS_SUPPRESSED` or `TELEMETRY_DENIALS_SUPPRESSED`.
The summary includes the suppressed count and the scope (`global` for Redis
or `worker` for in-memory storage). Window numbers count minutes since the Unix
epoch.

Each process queues up to 256 decisions. Its background thread opens a dedicated
connection to `DATABASE_URL` on demand and inserts batches. The connection uses
a 500 ms PostgreSQL statement timeout. The thread discards a batch after a
confirmed failure. If it loses the write result, it reconnects and retries the
same batch with the same event UUIDs so PostgreSQL can skip committed rows.
Reconnect backoff runs from one second up to 30 seconds. Request threads
enqueue without waiting for the sink, and the queue stays bounded during retries.

The worker counts drops in memory when the queue is full, the budget window
has expired, a counter increment fails, or a write definitively fails or is
skipped during reconnect backoff. Its next successful batch includes one
`TELEMETRY_AUDIT_DROPPED` row with decision `dropped`. The row's
`budget_details` contains `count`, `first_dropped_at`, and
`last_dropped_at` (UTC). The worker clears the reported count when the batch
commits. Budget suppression has its own markers. An idle worker holds its
count until it can write a batch. A process exit loses any drops still in memory.

Use an operator database role with read access to inspect recent drops.

```sql
SELECT created_at,
       (budget_details->>'count')::bigint AS dropped_events,
       (budget_details->>'first_dropped_at')::timestamptz AS first_dropped_at,
       (budget_details->>'last_dropped_at')::timestamptz AS last_dropped_at
FROM telemetry_audit_events
WHERE created_at >= now() - interval '1 day'
  AND event_type = 'TELEMETRY_AUDIT_DROPPED'
ORDER BY created_at DESC
LIMIT 100;
```

Use an operator database role with read access to inspect recent denials.

```sql
SELECT created_at, action, reason, community_id, installation_id, client_address
FROM telemetry_audit_events
WHERE created_at >= now() - interval '1 day'
  AND event_type = 'TELEMETRY_ACCESS' AND decision = 'deny'
ORDER BY created_at DESC
LIMIT 100;
```

The audit writer needs only `INSERT` on this table. The role that runs telemetry
retention needs `DELETE` and `SELECT` on `id` and `created_at` for the batch
predicate. Apply both grants if the same role runs the app and the cron job.
Keep audit read access restricted to operators who need it.

## Sample contract

POST JSON, no compression, at most 65,536 bytes and 100 samples:

```json
{
  "schema_version": "telemetry/1",
  "samples": [{
    "sample_id": "collector-00001",
    "sequence": 1,
    "device_id": "inverter-1",
    "source_id": "local-reader",
    "cadence_seconds": 30,
    "metric": "power",
    "unit": "W",
    "value": "123.5",
    "direction": "generation",
    "measurement_location": "pv_inverter",
    "quality": "measured",
    "observed_at": null
  }]
}
```

- `device_id`, `source_id` and cadence must match enrollment. Identifiers use
  ASCII letters, digits, `_`, `.`, `:`, `-`, at most 128 characters.
- Metrics are `power`/`W`, `energy_counter`/`Wh`, `interval_energy`/`Wh`,
  `state_of_charge`/`%`, and `device_fault`/`state`. Counter resets are not inferred. Interval energy
  also requires timezone-aware `interval_start` and `interval_end`; end equals
  observation time, start precedes end, duration is at most one day.
- Values are finite nonnegative magnitudes, at most 10^12 with nine decimal
  places, or at most 100 for state of charge. Device fault flags accept only
  zero or one and reject estimated quality. The local adapter must normalize
  any signed device convention into explicit directions without netting them.
- Locations/directions: `grid_connection` uses `import`/`export`;
  `pv_inverter` uses `generation`; `site` uses `consumption`/`generation`;
  `battery` uses `charge`/`discharge`, or `stored` for state of charge.
  Device fault flags exclusively use `device`/`status`.
- Quality is `measured`, `estimated` or `unknown`. Freshness does not upgrade
  quality or make a measurement validated for billing.
- Observation time is timezone-aware ISO 8601 or explicit `null`. Receipt is
  assigned by the server. Unknown observation/quality means unknown freshness;
  future observation means clock skew. Otherwise freshness expires after
  `max(60, 2 × cadence_seconds)` seconds. Receipt never establishes freshness.
- Observations beyond five minutes into the future or outside raw retention
  are rejected. Unknown fields, including device URLs/commands, are rejected.

There are 60 authenticated requests per installation per minute, including
invalid payloads, plus a 120 POST/minute IP limit. A 429 has `Retry-After: 60`.
Batch writes are atomic. Sequences are strictly increasing positive 64-bit
integers. Same ID, sequence and normalized contents are an idempotent retry;
they do not change receipt time or statistics. Changed duplicates, unknown
sequences at/below the watermark and out-of-order batches fail with 409.
The watermark survives sample expiry and credential rotation. After deletion,
the former credential and installation no longer exist.

Hourly aggregates contain min/max/mean/count grouped by metric, unit,
direction, location, quality, device, source and cadence. They are descriptive
statistics, including for counters; there is no power integration, counter
differencing, tariff application or billing conversion. Unknown observation
times produce no aggregate. Buckets use source time, never receipt time.

## Local forwarder

The [selected MQTT export](mqtt-selected-export.md) can enqueue explicitly
selected local sensor readings. Reader-specific hardware mappings remain pending.

`telemetry_collector.py` accepts normalized samples on stdin, persists them in
a private SQLite spool and forwards to a single locally configured endpoint.
It has no listener or device adapter. Use a private configuration file (0600)
and private spool directory (0700):

```json
{
  "installation_id": "c3fc9e27-60af-460b-8b83-ec81d533dcb9",
  "source": {
    "name": "Roof",
    "device_id": "inverter-1",
    "source_id": "local-reader",
    "cadence_seconds": 30
  },
  "spool": "/var/lib/openleg-collector/queue.sqlite3",
  "endpoint": null,
  "allowed_endpoints": [],
  "last_sequence": 0
}
```

This is local-only mode; it never sends a request and needs no credential.
To forward, set `endpoint` to the exact installation ingestion URL, add that
same URL to `allowed_endpoints`, and add the issued `credential`. External
endpoints require HTTPS with certificate validation; plain HTTP is accepted
only for literal loopback IPs. Redirects and environment proxies are disabled.
Allowlisting a different path cannot enable commands or general URL requests.

```sh
python telemetry_collector.py /private/collector.json enqueue < observation.json
python telemetry_collector.py /private/collector.json flush
```

The separate [experimental Fronius reader](fronius-experimental.md) can enqueue
compatible samples. Its hardware profile and measurement age remain unverified.

The stdin object contains the measurement fields from the sample example,
without `sample_id`, `sequence`, `device_id`, `source_id` or `cadence_seconds`.
The collector supplies identity and deduplication fields and preserves a null
observation timestamp. It does not replace it with local or receipt time.

Queue limits are 10,000 samples, 8 KiB per sample, 24 hours of queued age and
32 MiB of SQLite pages. A full queue rejects new samples; expired entries are
removed on enqueue/flush. It sends at most 100 samples/64 KiB per flush, with
source observations limited conservatively to the server's minimum one-day
retention, regardless of `source.raw_retention_days`. Before forwarding it also
drops observations approaching that limit, with a 30-second transit margin.
Changing server retention therefore cannot strand newer samples behind an
older buffered observation. It sends each batch with
a 10-second HTTP timeout. Retry state survives restart: 2-second exponential
backoff capped at 300 seconds, at most eight attempts. Authentication,
redirect, scope and validation failures block further automatic forwarding.
429, timeout and server errors retry. Counts are removed only after a valid
acknowledgment; IDs, sequences and observation timestamps survive retries.

Run `flush` from a local timer (for example every 30 seconds), including during
outages, so queue age cleanup continues. Stopping the collector also stops its
local cleanup. After correcting a blocked batch or rotating a credential,
`resume` explicitly resets retries. Replay conflicts require investigating the
spool; do not rewrite old observation times. Keep the spool across rotations;
when starting a new spool, set `last_sequence` to the server's `highwater`.
One spool belongs to one installation/source identity.

## Transport and trust

| Hop | Protocol, authentication and verification | Who or what you trust |
|---|---|---|
| Fronius inverter → collector | The reader polls the Solar API over plain HTTP at one configured, literal RFC1918 IPv4 address. It sends no credentials and cannot verify the inverter's identity. | The local network must protect the readings from interception and tampering. On a shared network, isolate the inverter on a private VLAN and allow only the collector to reach its Solar API. |
| MQTT broker → collector | MQTT 5 uses a dedicated broker username and password. TLS verifies the certificate chain and the literal broker IP. Use the system trust store or set `broker.ca_file` for your broker CA. Plaintext requires `broker.allow_loopback_plaintext: true` and a literal loopback IPv4 address in `broker.host`. In plaintext mode the collector still sends the broker username and password, without verifying the broker's identity. | Trust the broker to enforce access to the selected topics and let only trusted publishers write to them. Keep TLS on for a separate broker. For plaintext, bind the broker to loopback on the collector host and restrict access to that host. |
| Collector → OpenLEG API | The collector posts to the exact installation URL in `endpoint` and `allowed_endpoints`. It verifies the HTTPS certificate and hostname or IP, and follows no redirects. Plain HTTP requires a literal loopback IP. The API checks the bearer token against the stored SHA-256 hash for that installation and community. | Trust the chosen OpenLEG host to receive the samples. Use HTTPS whenever the API runs on another host. A loopback HTTP endpoint relies on the collector host to protect both the token and the samples. |

## Retention and operations

Raw data defaults to 7 days, hourly statistics to 90 days. Owners can select
1–7 raw days and 1–90 aggregate days. These are product defaults, not legal
retention claims, and do not alter billing retention. Raw expiry uses both
observation and receipt time; missing observations use receipt only to expire
data. Aggregates expire by observation hour. Expired rows are hidden even
before physical cleanup.

Schedule a daily POST to `/api/cron/cleanup-telemetry` with `X-Cron-Secret` on
each deployment. This is a required rollout step; merely registering the route
does not install an external scheduler. The job also deletes audit rows older
than 90 days, committing up to 5,000 audit deletions at a time. The response
includes `audit_events_deleted` alongside the sample and aggregate counts.
Profile, membership or community deletion cascades operational telemetry.
Installation deletion also removes the highwater. Sample expiry preserves it
against replay.
Backups follow the deployment's separate backup lifecycle.

Application errors expose fixed codes, with no samples, credential values or
SQL parameters. Collector output contains only states and counts. Reverse
proxies must not log Authorization headers or request/response bodies; the
enrollment/rotation response contains a one-time secret. Device credentials
stay in the local adapter and never belong in these payloads.
