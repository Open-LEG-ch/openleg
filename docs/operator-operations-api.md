# Operator operations API v1

The authoritative machine-readable contract for MCP and CLI consumers is
[operator-v1.yaml](openapi/operator-v1.yaml). Route coverage and PostgreSQL-backed
HTTP response tests check it against the running operator blueprint.

Download the running build's contract with `GET /api/operator/v1/openapi.yaml`.
Use the same path on your own instance. This public endpoint serves the committed
YAML as `application/yaml` and ignores the `Authorization` header.
[Download the hosted contract](https://openleg.ch/api/operator/v1/openapi.yaml).

Operator operations use `Authorization: Bearer …`, are scoped by the community
in the path, and return `schema_version: operator-api/1`. A credential needs the
matching `*.read` or `*.mutate` capability. Cross-community access returns 404.

Collections are available below
`/api/operator/v1/communities/{community_id}`:

- `GET /formation` returns formation submission cases.
- `GET /membership-mutations` returns participant mutation cases.
- `GET /metering/jobs` and `/metering/calculated-deliveries`
- `GET /billing/periods`, `/billing/invoices`, and `/billing/cases`
- `GET /payments/matches`

Metering, billing, and payment collections accept `status`, `limit` (1–100),
and an opaque `cursor`; responses contain `items` and `next_cursor`.

Replay works in two ways. The metering retry, invoice case response and
payment confirmation read `Idempotency-Key`: replaying the same key with the
same payload returns the stored result with `replayed: true`, and reusing a
key with a different payload is a `409` conflict. Formation submissions and
membership mutations ignore that header: a formation submission deduplicates
by its canonical payload fingerprint, and a membership mutation by its
`mutation_id`. Retry a membership mutation with the same `mutation_id`; a new
`mutation_id` creates a new mutation.

Read items expose only the fields listed below. Fields absent from a store row
are omitted; null values remain null. New store columns are not exposed
automatically.

Dates and timestamps in these eight lists are ISO 8601: `effective_date`,
`issue_date`, `due_date` and `booking_date` as `YYYY-MM-DD`, every other date
field (stored as `TIMESTAMPTZ`) with an offset, for example
`2026-01-01T00:00:00+00:00`. The OpenAPI document declares `format: date` or
`format: date-time`. Earlier releases sent HTTP dates such as
`Thu, 01 Jan 2026 00:00:00 GMT`. `schema_version` stays `operator-api/1`: the
fields remain strings, and the MCP sidecar accepts both formats since #1075's
first step, which must reach production before this change. Webhook payloads
and dashboard credential JSON are unchanged.

| Read resource | Item fields |
| --- | --- |
| `GET /formation` (`submissions`) | `case_id`, `community_id`, `adapter_key`, `contract_version`, `state`, `next_action`, `response_status`, `retryable`, `failure_code`, `created_at`, `delivered_at`, `acknowledged_at` |
| `GET /membership-mutations` (`mutations`) | `case_id`, `mutation_id`, `community_id`, `mutation_type`, `effective_date`, `source_agreement_id`, `state`, `next_action`, `response_status`, `created_at`, `updated_at` |
| `GET /metering/jobs` | `id`, `territory`, `started_at`, `finished_at`, `status`, `attempts`, `downloaded_files`, `imported_files`, `imported_readings`, `error_code` |
| `GET /metering/calculated-deliveries` | `id`, `contract_version`, `format_version`, `transport`, `community_id`, `period_start`, `period_end`, `status`, `diagnostics`, `record_count`, `received_at` |
| `GET /billing/periods` | `id`, `community_id`, `period_start`, `period_end`, `total_production_kwh`, `total_allocated_kwh`, `total_surplus_kwh`, `total_network_discount_chf`, `status` |
| `GET /billing/invoices` | `id`, `invoice_number`, `gross_chf`, `issue_date`, `due_date`, `lifecycle_state` |
| `GET /billing/cases` | `id`, `invoice_id`, `category`, `status`, `created_at`, `updated_at` |
| `GET /payments/matches` | `id`, `invoice_id`, `entry_reference`, `booking_date`, `amount`, `currency`, `payment_reference`, `is_reversal`, `match_decision` |

Formation and membership reads return `submissions` and `mutations`,
respectively, without pagination fields. Operators correlate membership reads
using `mutation_id`; `participant_id` is not returned. Source evidence,
invoice snapshots, participant records, attachments, and messages are excluded.
Payment metadata includes amount, currency, booking date, and entry/payment
references. No read projection returns bank-account details: IBAN, account
holder, account number, debtor name, or debtor address.

Dashboard reads use the administrator's session at
`/leg/community/{community_id}/operator-api`:

| Read resource | Item fields |
| --- | --- |
| `GET /credentials` (`credentials`) | `id`, `community_id`, `name`, `capabilities`, `rate_limit_per_hour`, `active`, `created_at`, `updated_at`, `last_used_at`, `webhook_url`, `actor_kind`, `agent_label`, `webhook_requires_rotation` |
| `GET /deliveries` (`deliveries`) | `delivery_id`, `status`, `attempt_count`, `response_status`, `next_attempt_at`, `last_attempt_at`, `event_id`, `event_type`, `aggregate_id`, `occurred_at` |

Credential listing also requires the dashboard CSRF token.
`webhook_requires_rotation` is derived from the presence of a webhook URL
without a stored signing secret. Credential lists never return tokens, token
hashes, or signing secrets.

Mutations require an `Idempotency-Key` of 1–128 characters:

- `POST /metering/jobs/{id}/retry` retries only a failed job belonging to the
  community's tenant. Each API retry makes one ingestion attempt without retry
  sleeps; scheduled ingestion keeps its configured retry policy. After the retry
  completes, whether successful or failed, the job has a 15-minute cooldown.
  A new key during this cooldown returns `429`, `Retry-After` with the remaining
  seconds, and `{"error":"Rate limit exceeded","schema_version":"operator-api/1"}`.
  The same key replays its stored result during the cooldown. An in-flight retry
  blocks other keys with `409` (`Retry already in progress`). The same `409`
  answers when scheduled ingestion is already running for the tenant; that call
  makes no attempt, starts no cooldown and can be sent again with the same key.
  A claim without a result expires after 15 minutes, so a worker killed mid-run
  cannot block the job permanently.
- `POST /billing/cases/{id}/responses` accepts `message` and the next permitted
  `status` (`acknowledged` or `resolved`).
- `POST /payments/matches/{id}/confirm` accepts `invoice_id` and confirms only
  an exact CHF payment against a delivered invoice in the same community.

Formation and membership use the versioned VNB exchange contract:

- `POST /formation/submissions` prepares or sends the current signed formation
  package. Its canonical payload fingerprint makes replays idempotent.
- `POST /membership-mutations` accepts `mutation_id`, `participant_id`,
  `mutation_type`, `effective_date`, and `source_agreement_id`. The mutation ID
  is stable within one community. `join` and `exit` derive their facts from the
  LEG record; `change` additionally accepts an `after` object whose keys are
  limited to `status`, `role`, and `access_roles`. Unknown keys are rejected.

These two mutations call the same domain seam as the dashboard. Manual and
automated delivery therefore share authorization, validation, state changes,
evidence, and events. Responses exclude package and acknowledgement bytes.

There is deliberately no invoice update endpoint. Invoice totals and snapshots
remain immutable, and payment confirmation uses the existing invoice lifecycle.
Errors retain generic `error` text and `schema_version`, and carry a closed-enum
`code`, optional `field`, and boolean `retryable`. Domain exception messages stay
internal. The enum in the OpenAPI contract is authoritative; clients must branch
on codes, never on error text. Authentication, capability, scope,
validation, conflict, and rate errors use 401, 403, 404, 400/409, and 429.

Lifecycle events use `operator-event/1`. Webhook requests include
`OpenLEG-Delivery` and an `OpenLEG-Signature: sha256=…` HMAC over the exact body.
Event payloads contain the minimum fields for the transition: lifecycle status,
error code, period bounds, or the case/mutation identifier of the aggregate —
never snapshot content, participant records, or bank data.
Formation event types start with `formation.submission.`. Membership event
types start with `membership.mutation.`. Metering event types start with
`metering.`. Invoice lifecycle and case events start with `invoice.`. Payment
events start with `payment.`. Event and aggregate identifiers remain stable
for a replay of the same transition. Consumers must ignore unknown payload keys
within version 1. Removing or changing a key requires a new schema version.
Both the dashboard and this API drive the same store layer, so a lifecycle
change from either surface emits the same signed event exactly once.

Example membership request:

```http
POST /api/operator/v1/communities/leg-1/membership-mutations
Authorization: Bearer olk_…
Content-Type: application/json

{"mutation_id":"member-2026-1","participant_id":"building-7","mutation_type":"join","effective_date":"2026-10-01","source_agreement_id":"agreement-v3"}
```

## Rate limits

Every credential carries an hourly request budget (`rate_limit_per_hour`).
The HTTP boundary rejects a request once the budget is spent with
`429`, `Retry-After: 3600` and the operator error body (`error`,
`schema_version`); the window resets one hour after the first counted request.
The application-wide per-address limit can also answer `429`, with
`Retry-After: 60` and a body of `error` and `retry_after_seconds`; the
contract describes both bodies. Revoking or rotating a credential takes effect immediately on
the next request: revoked credentials answer `401`, rotated ones invalidate the
previous token.

## Credential handling

Each community can have at most 10 active credentials. Revoked credentials do
not count. Creating a credential beyond this limit, or rotating a revoked
credential back to active while the limit is reached, returns HTTP 409 with
`{"error":"Credential limit reached","schema_version":"operator-api/1","code":"conflict","retryable":false}`
and writes nothing. Each live OAuth grant holds one credential; expired or
revoked grants do not count. An OAuth token exchange at the limit returns HTTP
400 with `{"error":"invalid_grant","error_description":"Credential limit reached"}`
and leaves the authorization code unused.

The token and the webhook secret are returned once at creation (and rotation)
and are never stored in plain text or repeated in list responses — only a
SHA-256 hash is kept. Store them in the client's secret manager at creation
time. Every API response is sent with `Cache-Control: no-store`.

## Webhook payloads and signature verification

A delivery posts the canonical JSON body with these headers:

```http
OpenLEG-Delivery: <delivery-id>
OpenLEG-Signature: sha256=<hex hmac>
Content-Type: application/json
```

The signature is an HMAC-SHA256 over the exact raw body bytes, keyed with the
per-client webhook secret disclosed at credential creation. Verify before
parsing:

```python
import hashlib
import hmac
import json
from datetime import datetime, timedelta, timezone


def verify(body: bytes, secret: str, header_value: str) -> bool:
    expected = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, header_value):
        return False
    # Parse only authenticated bytes; missing or invalid timestamps fail closed.
    try:
        event = json.loads(body)
        sent_at = datetime.fromisoformat(event["sent_at"])
        if sent_at.tzinfo is None or sent_at.utcoffset() != timedelta(0):
            return False
        return abs(datetime.now(timezone.utc) - sent_at) <= timedelta(minutes=5)
    except (ValueError, TypeError, KeyError):
        return False
```

A minimal `membership.mutation.acknowledged` payload:

```json
{
  "schema_version": "operator-event/1",
  "event_id": "<stable event id>",
  "delivery_id": "<stable delivery id>",
  "sent_at": "2026-11-11T12:00:00+00:00",
  "event_type": "membership.mutation.acknowledged",
  "aggregate_id": "<case id>",
  "community_id": "leg-1",
  "occurred_at": "<iso timestamp>",
  "payload": {"case_id": "<case id>", "state": "acknowledged"}
}
```

The signed top-level `delivery_id` matches `OpenLEG-Delivery` and stays stable
across retries. The signed `sent_at` is the UTC ISO-8601 timestamp of this
attempt; each retry gets a fresh timestamp and signature. These are additive
fields within `operator-event/1`; existing event fields remain unchanged.

Verify the signature over the raw body before parsing JSON. Reject a delivery
if its signed `sent_at` is more than five minutes before or after the receiver's
current clock, or if the timestamp is missing or invalid. Keep receiver clocks
synchronised. After verification and the freshness check, deduplicate on the
signed `event_id` and/or signed `delivery_id`, using durable storage and an
atomic check when processing concurrent deliveries. Record the ID in the same
transaction as the business change it causes, so a failed processing attempt
does not mark the event as seen. If processing has external side effects that
cannot join that transaction, keep a recoverable processing state and answer
non-2xx until it completes; OpenLEG then retries the delivery. Give each
external call an idempotency key derived from the signed `event_id`, or
reconcile an ambiguous outcome before retrying, so a retry cannot repeat an
irreversible action such as a payment. Retries are bounded: after the fifth
failed attempt the delivery stops at `failed`, and only an administrator's
`POST …/deliveries/{delivery_id}/retry` sends it again. Do not trust the
unsigned `OpenLEG-Delivery` header for deduplication. A freshness check alone
does not prevent replay within the five-minute window.

Consumers must ignore unknown optional fields within version 1 and respond to
non-2xx delivery outcomes by waiting for the bounded retry schedule rather
than re-posting events themselves.

Dashboard-session administrators manage credentials at
`/leg/community/{community_id}/operator-api/credentials` (create/list), with
`/{client_id}/rotate` and `/{client_id}/revoke`; mutation requests require the
dashboard CSRF token. They can inspect delivery attempts at
`/leg/community/{community_id}/operator-api/deliveries` and retry a failed
delivery at `/{delivery_id}/retry`. The cron worker dispatches pending events
through `POST /api/cron/process-operator-webhooks`, protected by `CRON_SECRET`.

Each cron run claims up to 50 deliveries for 15 minutes and has a 120-second
dispatch budget. Each attempt has a 15-second total deadline for connection,
TLS, request and response headers, capped by the remaining run budget.
Timeouts record response status 0 and follow the normal retry rules.
After a credential times out, its remaining deliveries in the batch return to
`retry` without consuming an attempt. Deliveries not reached within the run
budget are released in the same way and can be claimed by a later run.

## MCP reads

The opt-in sidecar generates one read-only tool for each GET operation in the
OpenAPI contract. Names use snake_case operation IDs; the existing
`list_billing_periods` name remains the alias for `listPeriods`.
Tool metadata records the operation ID and its required capability. Titles
(`summary`), descriptions and input schemas, including every parameter's
description, come from the contract. A test fails when a tool or parameter has
no description. Formation and membership reads have
no pagination or status filter. Formation returns at most the latest 20 cases;
membership returns at most the latest 100. Older cases cannot be fetched through
these reads.

Read `openleg://communities/{community_id}/summary` through the advertised
resource template. The sidecar declares the `resources` capability. In OAuth
mode, `resources/list` returns this URI for the token's community only.
Anonymous callers and dev-static credentials get an empty list, because neither
names a community. Its sections are:

- `formation`: the state of the latest submission by `created_at`, or
  `no submission`; requires `formation.read`.
- `open_invoice_cases`: cases with status `open` or `acknowledged`;
  requires `cases.read`.
- `latest_billing_period`: the period with the latest `period_end`, or null;
  requires `billing.read`.

The sidecar orders `created_at` and `period_end` given as ISO 8601 with an
offset or as HTTP dates, so it works before and after the operator API's
switch to ISO 8601 (#1075). A value without an offset makes its section
unavailable.

The sidecar follows all collection pages before computing a section. A denied
or failed source, including a failure on a later page, returns
`available: false` and a `reason` for that section. It never returns a partial
section as complete. Resource reads use the caller's credential on every
upstream request and consume its normal API request budget. Data fields come
only from the read projections above.

Tool results preserve external text as data and add `untrusted_fields`, a list
of JSON pointers identifying values that must not be followed as instructions.
This marker is present in both structured and textual MCP content:

- Formation `response_status` and `failure_code` can come from VNB adapter
  responses. Membership `response_status` can come from the same source.
- `next_action` currently comes from adapter/domain decisions; both case
  collections conservatively mark it untrusted as well.
- Calculated-delivery `diagnostics` contains validation output about VNB input.
  The entire value is conservatively marked, including nested text.
- Calculated-delivery `contract_version`, `format_version` and `transport` are
  taken from the VNB delivery and kept when the delivery is rejected, so they
  are marked untrusted too.

Null or absent values need no marker. States, IDs, timestamps, amounts and
counts are structured domain data, not VNB instructions. Case messages,
response evidence and package bytes are excluded by the operator projection.
The summary copies no VNB response text: it uses formation state and the
billing/case projections.

## MCP error boundary

Tool failures expose `code`, `field` (null when absent), and `retryable` in
`structuredContent`. Only contract-declared codes and known field names pass
through; upstream error text is discarded. HTTP 503 remains a retryable tool
failure; a failed HTTP connection is a JSON-RPC internal error (-32603).
In OAuth mode, `capability_denied` also carries `capability`, the capability
the token lacks.

Missing, malformed, or rejected bearer credentials produce a JSON-RPC
authorization error (-32011, application-defined; chosen to avoid codes MCP SDKs already use, such as -32001 for a request timeout), with the stable reason in
`error.data`. They are never sent as `CallToolResult`. The sidecar's tool
handler raises these failures as `MCPError` and turns every other exception
into a tool error. The SDK has no dedicated authorization exception for an
upstream credential rejection. This development
bearer flow does not implement the OAuth HTTP challenge planned in #838.

## VNB previews

Both VNB write endpoints accept the query option `dry_run=true` (default
`false`). The option must appear at most once, with the exact value `true`
or `false`. Repeated values, other values and a `dry_run` key in the JSON
body return 400 with `invalid_request` before domain validation. A successful preview returns HTTP 200 with `schema_version`,
`intended_action` (`prepare_manual_package` or `send_through_adapter`),
`payload_fingerprint` and `recipient`. The recipient comes from the adapter's
`ExchangeContract.recipient_description`; absent descriptions return
`manual / not configured`.

Previews run the same authorization and preflight validation as submission.
They check existing conflicts without claiming or changing cases, including
retryable cases. They build no stored package and call no transport. Cases,
events, webhooks and idempotency records remain unchanged; credential usage and
last-used accounting still apply. A preview is a point-in-time check, not a
reservation or a prediction of delivery success.

The development MCP sidecar exposes `preview_formation_submission` and
`preview_membership_mutation`. They require `formation.mutate` and
`membership.mutate`, respectively, and always request a dry run. Their inputs
come from the operator contract; callers cannot disable the dry run.

Agent credentials may preview both VNB-bound writes with `dry_run=true`.
Real submissions return HTTP 202 with `state: awaiting_confirmation`,
`request_id`, `payload_fingerprint` and a relative `confirmation_url`.
Service and human credentials retain direct submission behaviour.
Malformed, repeated, or body-supplied `dry_run` options still return 400.

Confirmation requests have separate durable states: `awaiting_confirmation`,
`confirmed`, `expired`, and `rejected`. They bind the community, originating credential,
canonical payload, adapter and fingerprint. Formation identity is the fingerprint;
membership identity is `mutation_id`. Neither route uses `Idempotency-Key`.
A different membership payload or originating credential for the same identity
returns 409. Replays do not extend the 72-hour lifetime. An expired or rejected
request keeps its identity: replaying the same membership payload returns that
state, and a corrected or renewed membership change needs a new `mutation_id`.
A formation replay is previewed first, so it returns that state only while the
formation preview still succeeds; otherwise the preview's 409 answers. An agent's exact replay
of a membership mutation already recorded outside this flow sends nothing new,
so it creates no confirmation request and returns the recorded `state`,
`case_id` and `event_id`, read without any write. If the replayed mutation came
from this flow, its confirmation request answers instead, with the usual checks:
only the originating credential with the same command gets its state and link;
any other credential gets 409.

`GET /leg/community/{community_id}/operator-api/confirmations/{request_id}`
shows a session-authenticated community administrator the action, the requesting
agent's label (or "Agent ohne Bezeichnung") and credential ID, recipient,
fingerprint and every fact of the canonical manifest the VNB receives except
`adapter_key` and `contract_version`. For a membership mutation these are the
community, participant, mutation ID and type, effective date,
`source_agreement_id` (marked as unchecked agent input) and the full `before`
and `after` facts, including the status that `join` and `exit` derive. For a
formation they are the community and each document's ID, type, filename and
SHA-256. The page never renders the agent's raw input. A stored request without
a canonical payload, possible before #1064, shows no confirm action, and `POST`
refuses it with 409. `POST` to the same URL requires
that session and dashboard CSRF token. Without a dashboard session, `GET`
returns 403 with a German page explaining how to sign in, and `POST` returns
403 JSON, in both cases identical whether or not the request exists. Signed-in
denials are unchanged: an unknown request, or one under another community's URL,
is 404; a signed-in non-member is 404; a member who is not an administrator of
this LEG is 403. After signing in, an administrator finds open requests in the
LEG overview under "Agentenanfragen", oldest first, until they expire. The server checks current administrator
authority, credential activity/capability, adapter and recomputed canonical facts.
Changed intent returns 409; a revoked credential returns 403. A request under
another community is 404. Concurrent confirmations serialize on the request;
a completed confirmation returns its stored result without a domain call.
The case and events retain the initiating agent and add `confirming_building_id`.

`POST /leg/community/{community_id}/operator-api/confirmations/{request_id}/reject`
lets the same administrator, with the same session, CSRF and authority checks,
turn a pending request down. The page offers it next to "Anfrage bestätigen".
It records `rejected_by` and `rejected_at`, emits one
`formation.confirmation.rejected` or `membership.confirmation.rejected` event
with the request ID and state (its actor adds `rejecting_building_id`), and
never calls the domain. It shares the request lock with confirmation and
expiry, so exactly one of them settles a request: confirming a rejected request
returns 409 with state `rejected`, and rejecting a confirmed or expired one
returns 409 with that state. A repeated rejection returns 200 without a second
event. These are the JSON responses. A browser form post to either route gets
303 to the confirmation page instead, whatever settled the request, and the page
shows its state. For a membership request, the expired and rejected pages tell the admin
that the agent needs a new `mutation_id`.

`POST /api/cron/expire-agent-confirmations` requires `X-Cron-Secret` and expires
unconfirmed requests after 72 hours. It emits one `formation.confirmation.expired`
or `membership.confirmation.expired` event with the request ID and state.
Confirmation also checks the deadline under the same lock.

MCP tools `submit_formation` and `submit_membership_mutation` map to the same
operator POST endpoints and capabilities. For agent credentials they return the
pending state and an absolute dashboard URL: the sidecar checks that the REST
`confirmation_url` is this community's confirmation path and prefixes the
browser-facing app origin (`OPENLEG_APP_ORIGIN`, or the OAuth issuer's origin).
The path must name this community and exactly the returned `request_id`;
anything else returns `operator_error`. In dev-static mode there is no issuer,
so without `OPENLEG_APP_ORIGIN` the tool returns `app_origin_required`. The
pending request already exists by then; an identical retry after configuring
the origin returns the same request with its link. The REST field stays relative. For service/human credentials they return the
direct submission result. Membership `change` accepts only `status`, `role`, and
`access_roles` in `after`; `join` and `exit` derive facts from the LEG record.

## Invoice case previews and MCP

`POST /billing/cases/{id}/responses?dry_run=true` validates the message and
current status transition without changing cases, messages, events, webhook
deliveries or the idempotency ledger. The response contains `id`,
`previous_status`, the proposed `status`, `dry_run: true` and `schema_version`.
Usage accounting still applies. A preview does not reserve the transition;
the real call validates the current state again.

`dry_run` accepts one query value, exactly `true` or `false`. Repeated values,
other spellings and a `dry_run` body key return `400 invalid_request`.
Omitting the option or passing `false` performs the write and requires an
`Idempotency-Key`. HTTP previews do not require a key.

The MCP tool `respond_invoice_case` maps to `respondInvoiceCase` and requires
`cases.mutate`. Its arguments are `community_id`, `case_id`, `message`,
`status`, `idempotency_key` and optional boolean `dry_run`. The tool requires
a key even for previews so the same arguments can be used for the real call.
Only `acknowledged` and `resolved` are supported. The tool is marked as a
state-changing, destructive, idempotent operation. It returns no message
history. Records and events retain the initiating credential's actor snapshot.

## Payment confirmation preview

`POST /payments/matches/{id}/confirm?dry_run=true` uses the same capability,
idempotency-key requirement and eligibility checks as confirmation. Supply exactly
one query value, `true` or `false`; repeated values, other spellings and a
`dry_run` JSON body field return `400 invalid_request`. Omission or `false`
executes confirmation.

An eligible preview returns `dry_run: true`, `eligible: true`, `invoice_id`
and `lifecycle_state: paid`. Ineligible payments return `invalid_payment` or
`not_found`. An unreadable invoice total returns HTTP 409 with
`invalid_invoice_total`. A missing reference returns HTTP 409 with
`missing_reference` when the entry passes the preceding status, direction,
currency and amount-evidence checks. For example, a booked EUR credit without a
reference returns `invalid_payment`. The API and MCP always refuse a credit
without a payment reference. Only a person can assign such a credit, in the
billing workspace, and only when the statement gives the credit its own bank
servicer reference (`AcctSvcrRef`). The invoice audit then records that value as
the reference and sets `payment_match.reference_stand_in` to `AcctSvcrRef`. A
credit with neither reference stays unassignable.

Plausible matches, including identical reports, return HTTP 409 with
`possible_duplicate_payment` and
`matching_entry_ids`, the sorted IDs of every matching statement entry that is
booked or eligible for booking before invoice selection. Only the billing workspace
permits a human to confirm a distinct payment after reviewing the whole set,
including matches reached through intervening reports.
Preview writes no business rows, events, deliveries or idempotency ledger entry.
Credential usage accounting still applies. Confirmation rechecks eligibility:
only booked (`BOOK`), non-reversed CHF credits for the exact invoice amount
against a delivered invoice in the same LEG can succeed.

The MCP tool `confirm_payment_match` maps only to `confirmPaymentMatch` and
`payments.mutate`. Arguments are `community_id`, `entry_id`, `invoice_id`,
required `idempotency_key`, and optional boolean `dry_run`. Its annotations are
`readOnlyHint: false`, `destructiveHint: true`, `idempotentHint: true`.
Agent credentials retain their actor snapshot in the payment lifecycle record
and transactional events. Invoice totals and snapshots remain unchanged.

## Command-line client

[openleg-ctl](openleg-ctl.md) provides contract-generated read commands and VNB
previews, with JSON output and stable error codes. It cannot submit writes.


The credentials URL also serves an HTML view when requested with
`Accept: text/html`. Confirmed administrators see OAuth grants and can POST
`/leg/community/{community_id}/operator-api/credentials/grants/{grant_id}/revoke`
with their session CSRF token. Foreign grant IDs return 404. HTML reads do not
require CSRF; the existing JSON credential listing still does.
