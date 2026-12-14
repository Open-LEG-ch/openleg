# OpenLEG data catalog (#516)

One section per store domain. A maintainer reads this before touching data.
Each section states: what personal or energy data it holds, its purpose, its
owner inside a LEG, its sensitivity, whether output is resident-visible, and
whether a consent gate applies. Field names are cited from
`store/schema.py`; a test pins that the catalog keeps matching the schema.

## Data policy where it binds

Citizen meter data (smart-meter readings, 15-minute series, per-building
consumption) stays within each LEG. It is never sold and never aggregated for
third parties. Neighbour discovery output always carries the neighbour consent
gate: an inner join on `consents.share_with_neighbors`, fail closed, and a
count uses conditions identical to its list.

Operational household telemetry has its own explicit sharing grants; neighbour
consent and community administrator roles do not grant telemetry access.

## store/equipment

The equipment advisory workflow is documented under `store/advisories` below.

- Table: `equipment_records` (DDL in `store/equipment.py`).
- Holds: owner `building_id`, record UUID, creation/update times and a private
  JSON record. It contains manufacturer/model, firmware, logger, AC kW and
  optional PV DC kWp, cloud dependency, installer-access state, optional serial,
  named remote users, network details and private notes. Checklist, manual
  vendor-cloud review and backup capability each retain separate evidence kind,
  review date and optional public documentation URL.
- Purpose: owner inventory and preparation of installation-specific tasks for
  an installer. No scanning, telemetry ingestion or device-control commands.
- Owner: the currently verified building owner. Neither LEG membership nor
  telemetry enrollment is required. Every read, edit, download and deletion
  checks the owner session against the current verified building record.
- Sensitivity: private installation and access information. Neighbour consent,
  community administrator status and telemetry grants confer no access.
- Evidence: owner reports, device observations and owner-entered installer
  evidence stay distinct. Known sources need a non-future review date.
  OpenLEG does not verify these assertions. Manufacturer/model/firmware changes
  reset the checklist, cloud review and backup assertions to unknown.
- Handoff: an explicit owner action downloads allowlisted device facts,
  findings, action states, dates and public source links. It excludes profile
  data, serials, named remote users, network details and private notes. The
  owner reviews the remaining device fields and links before sharing. Nothing
  is emailed automatically. Responses use no-store and no-referrer headers.
- Retention: until equipment or profile deletion; the JSON evidence lives in
  the same row and the owner FK cascades on profile deletion. There is no
  independent checklist history. Downloads are outside database deletion.

## store/telemetry

- Tables: `telemetry_installations`, `telemetry_samples`,
  `telemetry_aggregates`, `telemetry_shares` (DDL in `store/telemetry.py`).
- Holds: installation/community/owner identity, hashed ingestion credential,
  device/source identity, sample sequence and deduplication fingerprint,
  metric, unit, value, direction, location, quality, cadence, source observation
  and server receipt times. Hourly descriptive statistics retain those dimensions.
- Derived state: `notice_refresh_pending` records deferred notice processing.
  It contains no sample or error details and clears on successful reconciliation.
- Purpose: private operational observations. No meter import, allocation,
  billing input, device credentials or control commands.
- Owner: the verified, confirmed community member who enrolled the installation.
- Sensitivity: household energy data; never sold or aggregated for third parties.
- Access: owner dashboard session, or an explicit `telemetry_shares` grant to a
  verified confirmed member of the same community. All reads, exports and
  aggregates check current access. Neighbour consent grants no access alone.
  The shared power view additionally requires active neighbour consent for
  other owners, strips private labels and owner/notice state, and counts only
  authorized sources. Its three-profile minimum does not anonymize individual
  grant-visible readings. The computed view is not stored or cached.
- Retention: product defaults of 7 days raw and 90 days aggregates; shorter
  whole-day settings and owner deletion supported. Read-time expiry and the
  cleanup cron enforce separate operational horizons. See `docs/telemetry.md`.
- Credentials: ingestion-only, installation/community-bound, hashed at rest;
  rotation preserves the sequence watermark. Deletion cascades all four tables.

The disposable village adapter additionally keeps a local manual source state
(current/previous credential, last sample payload and pause flag) in private
workspace files. These are excluded from community archives and removed by
workspace reset or expiry; they do not enter regulated meter or billing tables.

## store/telemetry_notices

- Table: `telemetry_notices` (DDL in `store/telemetry_notices.py`, initialized
  with telemetry tables).
- Holds: installation reference, bounded condition/channel codes, episode count,
  active flag, raised/acknowledged/snoozed/resolved timestamps and recovery code.
  No copied samples, free text, device credentials or delivery addresses.
- Purpose: owner action prompts with one-hour acknowledgement cooldown and
  distinct recovery states. Derived on ingestion and owner reads.
- Sensitivity: private household operational state; never sold or aggregated
  for third parties. No access through sample sharing or administrator status.
- Access: current verified owner with confirmed community membership. Mutations
  require the dashboard session's CSRF token and current episode.
- Retention: active rows remain until resolution or installation deletion.
  Resolved rows use the installation's raw-data horizon, including read-time
  expiry and the existing cleanup cron. Installation, owner membership/profile
  and community deletion cascade the rows. No separate acknowledgement history.

## store/building

- **Tables:** `buildings`
- **Holds:** `building_id`, `email`, `address`, `lat`, `lon`, `plz`,
  `building_type`, `annual_consumption_kwh`, `potential_pv_kwp`, `user_type`,
  `verified`, `city_id`, `referrer_id`, `bfs_number`, `municipality_name`,
  `canton`, `roles`, `has_solar`, `preferred_locale` (German or Swiss French)
- **Purpose:** resident registration and readiness; the map of consenting
  neighbours. The owner weather view uses existing `lat`/`lon` locally to choose
  a cached public forecast point. It sends no household coordinates upstream and
  stores no household location in the public forecast cache.
- **Owner:** the resident (each row is one household's record).
- **Sensitivity:** personal + energy; citizen meter data stays within each
  LEG and is never sold, never aggregated for third parties.
- **Resident-visible:** yes, but only consent-gated: `get_all_buildings`,
  `get_all_building_profiles` and `get_neighbor_count_near` inner-join
  consents on `share_with_neighbors = TRUE`. Self-views
  (`get_building`, `get_building_for_dashboard`) are `LEFT JOIN` by design
  because a member reads their own record.
- **Consent gate:** applies to every other-resident-visible output.

## store/interest

- **Tables:** `coverage_requests`; also reads verified rows from `buildings`.
- **Holds:** `email`, optional `address`, `plz`, `municipality_name`, `canton`,
  `bfs_number`, `roles`, `has_solar`, `preferred_locale`, verification token and timestamps.
- **Purpose:** preserve demand when an address cannot be checked, publish an
  anonymised municipality count, notify verified participants when that count
  grows, and provide a private operator follow-up list.
- **Owner:** the person who submitted the interest.
- **Sensitivity:** personal. Public and Gemeinde outputs are aggregate only;
  names, addresses and contact details are never included.
- **Resident-visible:** only the municipality total, shown as `0`, `< 3`, or
  the exact count from three onward.
- **Consent gate:** email verification is required before any count or
  notification. Map visibility remains separately opt-in.
- Notification language follows the same canonical verified record and consent
  selection as the recipient. The email-only legacy reader retains its return shape.

## store/consent

- **Tables:** `consents`, `data_consents`
- **Holds:** `share_with_neighbors`, `share_with_utility`, `updates_opt_in`,
  `consent_version`, `consent_timestamp`; `data_consents` carries the tier
  (`tier`), `share_with_municipality`, `share_anonymized_research`,
  `revoked_at`.
- **Purpose:** the live consent value every gate reads; revocation is
  immediate for future visibility (it does not delete past records).
- **Owner:** the resident.
- **Sensitivity:** consent data itself.
- **Resident-visible:** no direct output; it governs other outputs.
- **Consent gate:** this IS the gate.

## store/contact_request

- **Tables:** `contact_requests`, `contact_request_events` (schema in
  `store/contact_request.py`, called by `store/schema.py`).
- **Holds:** participant references, status, consent and expiry timestamps,
  profile fingerprints, explicitly approved email/phone snapshots, and events
  recording actor, action, field names and time. Events contain no contact values.
- **Purpose:** private contact requests between verified registered households
  in the same BFS municipality. Coverage-only interest records have no resident
  dashboard and are not candidates.
- **Owner:** the two participating residents, independently of LEG membership.
- **Sensitivity:** personal contact and consent data. These records are excluded
  from the community operations archive because a LEG administrator does not own
  either resident's private matching history.
- **Resident-visible:** each person sees only their requests. Before mutual
  acceptance, candidates have opaque, viewer-bound handles and no identifying
  details. After acceptance, only the other person's selected fields appear.
- **Consent gate:** both profiles must remain verified, have the same nonempty
  BFS number, different email identities, and allow neighbour discovery. Request
  and acceptance each require explicit field selection. Changed profile or
  discovery-consent fingerprints invalidate old grants. Private HTTP responses
  carry `no-store` and `no-referrer`. Notifications go separately to each person
  and contain no other participant's identity or contact details.

## store/contact_case

- **Tables:** `contact_cases`, `contact_case_messages`, `contact_case_events`,
  `contact_case_reply_attempts` (schema in `store/contact_case.py`, called by
  `store/schema.py`).
- **Holds:** one case per public topic-form submission or website change
  report: `topic`, `status`
  (`open`, `answered`, `closed`), `submitter_name`, `submitter_email`, `locale`,
  the topic's structured `fields` (VNB process: VNB, filing channel, source
  link; filing report: VNB, filing channel, filing date, outcome; SDAT
  onboarding and pilot partner: organisation and whether it is a VNB or a LEG;
  website change: VNB name, page URL, observation time, content fingerprint
  and the optional directory entry ID),
  the AgentMail `thread_id`, the confirmation delivery state and timestamps,
  and `form_nonce`, the random one-time value from the signed form token that
  stops a token opening a second case (for a website change, a hash of page
  URL and fingerprint, so a resent report opens no second case), `answered_through_id`, the newest
  message log entry a team reply has answered, and `attention`
  (`body_unavailable` when an inbound body above the webhook's inline limit
  could not be loaded from AgentMail, or its HTML held no readable text within
  the cap, and a placeholder was stored). The append-only message log holds each
  entry's `direction`, `sender`, `body` (capped at `MESSAGE_MAX_CHARS`) and
  time. The submission is the first entry. The append-only event log records
  when an admin closed the case and when inbound mail reopened it. A reply
  attempt holds, per case and reply text, a hash of the recipient and text,
  the provider message it answers, the log boundary, the time of its last
  send attempt and, once logged, the outbound entry id. A retry of the same
  text reuses the attempt's target and AgentMail idempotency key, or sends
  nothing when the reply is already logged and the admin's page shows no
  newer inbound mail. It is replaced by the
  next attempt with the same text and deleted with its case.
- **Purpose:** answer the submitter, record what OpenLEG learns about VNB
  processes and filings, and follow up on SDAT onboarding questions and pilot
  offers for the open filing packet. Outbound mail goes only through
  `agentmail_sender.py`; inbound replies arrive through the verified AgentMail webhook, matched by thread.
- **Owner:** the platform operator.
- **Sensitivity:** personal contact data and free text the submitter chose to
  send. Website change cases, opened by the internal website monitor through
  `POST /api/internal/website-changes`, have no submitter email and refuse
  reports holding an email address or phone number. The confirmation email never repeats submitted text. Unmatched inbound
  mail stays in `store/ops` with only the short preview.
- **Resident-visible:** no; the public form writes, only OpenLEG admin pages read.
- **Consent gate:** none; the form names the purpose, AgentMail as processor
  and the retention horizon before submission.
- **Retention:** `purge_closed_cases`, run by `POST /api/cron/purge-contact-cases`,
  deletes each closed case and its message log `CLOSED_CASE_RETENTION_MONTHS`
  (12) after closing. Open and answered cases stay. A case cited as directory
  evidence stays; the cron answer holds counts only.

## store/cluster

- **Tables:** `clusters`, `cluster_info`
- **Holds:** provisional cluster assignments (`building_id`, cluster id,
  scores).
- **Purpose:** formation suggestions before a LEG exists.
- **Owner:** the platform until a LEG forms; derived from consent-gated
  profiles only.
- **Sensitivity:** derived personal data; inherits the building domain's
  bounds.
- **Resident-visible:** only through consent-gated profile reads that feed
it.

## Community operations archive

- **Interface:** confirmed LEG administrators use the private
  `/leg/community/<community_id>/archive` controls to export, validate, and
  restore `openleg-community-archive/3` JSON (exact version 1 and 2 imports remain supported).
- **Contents:** the selected community, its member profiles and consent
  metadata, formation and signed documents with participant manifests and
  signature receipts, correspondence and attachments,
  metering mappings and readings, billing policies and periods, line items,
  immutable invoices, delivery/correction records and lifecycle events,
  accepted VNB sources and withdrawals, VNB handover/mutation evidence, payment
  reconciliation, invoice questions and attachments, role audit, batteries,
  community-owned operator events and completed case/payment replay responses
  bound to archived parents. In-flight reservations, deployment-specific
  metering retries and orphan keys are excluded.
- **Scope:** every query starts from `community_id`; profiles are limited to
  current community members. Tokens, unrelated profiles, other communities,
  platform operations and public reference data are excluded. Live operator
  credentials, webhook dispatch/rate usage and tenant-wide scheduler state
  require destination configuration; owner-only telemetry/equipment/contact
  grants are outside the administrator's archive scope.
- **Manifest:** records SHA-256 hashes per dataset, kWh/kWp/CHF units,
  Europe/Zurich and UTC time-zone conventions, schema version, and source
  provenance. Binary values use tagged base64 objects; dates and decimals use
  tagged ISO/string values so a round trip does not lose their database type.
- **Restore:** dry-run checks version, hashes, record shape, relationships, and
  target conflicts without writes. Restore uses one database transaction,
  preserves identifiers and audit links, and ignores identical key conflicts
  on repeat runs.
- **Consent gate:** inherited from its inputs (`get_all_building_profiles`
  is gated).

## store/metering

- **Tables:** `metering_points`, `metering_point_readings`, `sdat_imports`,
  `sdat_veracity_flags`
- **Holds:** the VNB metering point registry (`metering_point_id`,
  `vnb_community_id`) and the 15-minute E66 series (`total_kwh`, `grid_kwh`,
  `community_kwh`, `direction`, `measured_at`); the import ledger and its
  veracity flags (`window_start`, `window_end`, `kind`).
- **Purpose:** billing-grade energy accounting per metering point.
- **Owner:** the LEG whose metering points are assigned to it; data arrives
  from the VNB (validated E66 deliveries).
- **Sensitivity:** citizen meter data. Stays within each LEG, never sold,
  never aggregated for third parties.
- **Resident-visible:** neighbour-consent-gated for neighbour views
  (pinned by #509's privacy contract and the consent audit #518); operators
  see their LEG's periods.
- **Consent gate:** applies to neighbour-visible shapes.

## store/calculated_values

- **Tables:** `vnb_calculated_values_deliveries`, `vnb_calculated_values_events`
- **Holds:** VNB case, source, period, content and evidence fingerprints,
  normalized quarter-hour LEG allocations, validation diagnostics, and the
  original evidence bytes. Append-only withdrawal events preserve the source
  delivery ID, tenant/community scope, authenticated admin-token principal,
  operator's reason, request fingerprint, idempotency key and event time.
- **Purpose:** independent VNB evidence for the billing allocation check.
- **Owner:** the LEG identified by `community_id`; access is tenant-scoped
  through its administrator's `city_id`.
- **Sensitivity:** citizen meter data and original VNB evidence. Raw evidence
  stays out of logs and operator list responses.
- **Resident-visible:** no; operators see only safe delivery metadata.
- **Consent gate:** not neighbour-visible; admin authentication and tenant
  scope apply.

## store/meter

- **Tables:** `meter_readings`
- **Holds:** manual/CSV smart-meter readings per building
  (`building_id`, reading date, `total_kwh`).
- **Purpose:** consumption input for readiness and early billing runs
  before SDAT metering exists.
- **Owner:** the resident.
- **Sensitivity:** citizen meter data; same LEG bounds.
- **Resident-visible:** own data only.
- **Consent gate:** not neighbour-visible.

## store/sdat_ingestion

- **Tables:** `sdat_ingestion_schedules`, `sdat_ingestion_runs`,
  `sdat_e66_sender_changes`, `sdat_e66_rejections`
- **Holds:** tenant schedule settings, timestamps, safe status/error codes, and
  aggregate imported file and reading counts. The E66 configuration history
  holds the approved sender codes and operator session identifiers. Rejected
  attempts retain the document ID, SHA-256 and safe reason codes.
  This store does not hold file names,
  credentials, document contents, or metering point IDs.
- **Purpose:** scheduled SDAT operation, overlap prevention, and recovery audit.
- **Owner:** the LEG operator for the configured tenant.
- **Sensitivity:** operational metadata. Aggregate reading counts can disclose
  delivery volume and remain operator-only.
- **Resident-visible:** no.
- **Consent gate:** not applicable; admin and cron authentication apply.

## store/sdat_replies

- **Tables:** `sdat_replies`
- **Holds:** one row per SDAT reply OpenLEG owes: territory, reply type and
  reason code, the original message's document ID, type, sender and receiver
  EICs and creation time, receipt time, deadline, send state, attempts, a safe
  error type, when a `publishing` reply was last checked and the sent file
  name. A delivery whose header cannot be read is
  identified by the SHA-256 of its bytes instead of a document ID. It holds no
  document contents, readings, metering point IDs or credentials.
- **Purpose:** prove that required SDAT replies were sent on time and keep
  retries idempotent.
- **Owner:** the LEG operator for the configured tenant.
- **Sensitivity:** operational metadata about market partner exchanges.
- **Resident-visible:** no.
- **Consent gate:** not applicable; admin and cron authentication apply.

## store/billing

- **Tables:** `billing_periods`, `billing_tariffs`, `invoices`,
  `billing_line_items`, `invoice_corrections`, `invoice_lifecycle_events`,
  `invoice_delivery_jobs`
- **Holds:** tariffs (`internal_price_chf_per_kwh`, `grid_fee_chf_per_kwh`,
  frozen `policy_snapshot`), per-member invoice lines, lifecycle and delivery
  state. Draft reconciliation binds participants to their server-generated
  registration references. Issued provenance contains only its own participant's
  reference. These references authorize retained-record ownership, not login.
- **Purpose:** the LEG's financial accounting and member invoices.
- **Owner:** the LEG (operator approves); members see their own invoices.
- **Sensitivity:** financial personal data.
- **Resident-visible:** own invoices only; the operator workspace is
  admin-gated. Member reads and questions require the current registration to
  match the frozen invoice reference. Missing legacy references fail closed;
  they are never inferred from a current profile or email. Operator retention
  reads remain available. Member display fails closed on unreadable figures (#528).
- **Migration:** initialization invalidates unissued pre-proof drafts that have
  no registration map and no invoices. Their amounts, source references and
  reconciliation remain retained. Operators can prepare the same window again
  from its still-accepted evidence; no registration is assigned to the old draft.
  Existing non-empty profile tokens are preserved. Missing profile tokens receive
  fresh random identities for future billing only, without backfilling invoice
  provenance or granting historical access.
- **Consent gate:** not neighbour-visible.

## store/unavailable

- **Tables:** none; defines `PublicDataUnavailable`, which strict public
  readers in `store/profile`, `store/registry` and `store/ranking` raise when a
  database read fails.
- **Holds:** no records.
- **Purpose:** let the public API answer 503 instead of presenting a failed read
  as empty or missing data.
- **Owner:** the deployment.
- **Sensitivity:** none.
- **Resident-visible:** no.
- **Consent gate:** not applicable.

## store/invoice_identity

- **Tables:** no additional tables; reads original registration references in
  `buildings` and frozen billing snapshots.
- **Holds:** no independent records. Billing reconciliation and issued provenance
  retain the references under `store/billing` retention.
- **Purpose:** compare and lock the original participants before persistence or
  issuance, and share the registration predicate used by member invoice reads.
- **Owner:** the LEG's accounting process.
- **Sensitivity:** opaque household references associated with financial records.
- **Resident-visible:** only the member's own retained invoice is accessible when
  its frozen reference matches the current registration.
- **Consent gate:** financial ownership and operator capabilities apply;
  neighbour-sharing consent grants no access.

## store/battery

- **Tables:** `community_batteries`, `community_battery_shares`
- **Holds:** one shared storage battery (Quartierakku) per community:
  capacity in kWh, annual cost in CHF, its billing participant ID, and one
  cost share in percent per participant. The billing-period snapshot freezes
  charged, discharged, directly sourced and battery-sourced energy.
- **Purpose:** the shared asset behind the battery cost-share lines that the
  billing draft and the invoices carry.
- **Owner:** the LEG (operator records the asset and the shares).
- **Sensitivity:** financial data about the community, cost shares per
  building.
- **Resident-visible:** the asset and its shares appear on the LEG
  dashboard; members see the community's cost split.
- **Consent gate:** not neighbour-visible.

## store/invoice_query

- **Tables:** `invoice_queries`, `invoice_query_messages`,
  `invoice_query_events`
- **Holds:** an invoice-scoped question category and status, private messages,
  optional PDF evidence, and append-only status events with actor and time.
- **Purpose:** let a member question an immutable invoice and follow the
  operator's response without changing the invoice snapshot. Attachment reads
  join the message to its case and require the owner or the authorized
  operator's community scope.
- **Owner:** the invoiced member and the issuing LEG.
- **Sensitivity:** financial correspondence and optional personal evidence.
- **Resident-visible:** only to the invoice participant; operators are scoped
  to the invoice's community.
- **Consent gate:** invoice ownership or community capability, not neighbour
  consent.

## store/profile

- **Tables:** `municipalities`, `municipality_profiles`,
  `municipality_pv_panel`, `elcom_tariffs`, `sonnendach_municipal`
- **Holds:** public energy facts per Gemeinde (tariffs in `total_rp_kwh`,
  `grid_rp_kwh`, solar potential, production/consumption MWh).
- **Purpose:** public Gemeindeprofil pages and the value-gap calculation.
- **Owner:** public data (ElCom, BFE Sonnendach, Energie Reporter), refreshed
  by the platform.
- **Sensitivity:** public; figures name their basis (`data_sources`,
  provenance panel).
- **Resident-visible:** yes, public by design.
- **Consent gate:** none (no personal data). Reads are cached per
  municipality (#527) with refresh-seam invalidation.

## store/public_data

- `public_data_holds` stores flagged ElCom, Energie Reporter, Sonnendach and
  MeteoSwiss deliveries with their scope, rule, delivery identity, and baseline.
- Pending holds keep the source payload for operators to download. Release or
  discard clears the payload and keeps the reviewer, decision, and review time.
- The table tracks alert attempts and forecast release intents. Only an operator
  browser session can review a hold. Residents see the published data.

## store/email_queue

- **Tables:** `scheduled_emails`
- **Holds:** `building_id`, `email` (recipient address), `template_key`,
  `send_at`, `status`, `error_message`, `retry_count`.
- **Purpose:** outbound system emails (welcome, magic links, invoices,
  nudges).
- **Owner:** the platform, on behalf of the LEG.
- **Sensitivity:** personal (addresses).
- **Resident-visible:** no. Hygiene pinned by #519: addresses scrubbed on
  send/cancel, bounded retries, 90-day terminal cleanup, FK `ON DELETE
  CASCADE`.

## store/utility

- **Tables:** `utility_clients`
- **Holds:** VNB/EVU contacts (`company_name`, `contact_email`,
  `kanton`, service territory), plus German or Swiss French `preferred_locale`
  for account email.
- **Purpose:** routing LEG applications and consents to the right grid
  operator.
- **Owner:** the utility (business contact data).
- **Sensitivity:** business contact data.
- **Resident-visible:** no.
- **Consent gate:** none.

## store/utility_intake

- **Tables:** `utility_intake_credentials`, `utility_intake_events`
- **Holds:** territory-scoped Netzbetreiber intake credentials: public
  `key_id`, utility `client_id`, `territory`, `capabilities`, a SHA-256
  `secret_hash`, issuer and revoker identifiers, `rotated_from`, `revoked_at`
  and `last_used_at`. The audit table records each authenticated intake attempt
  with the credential and key ID, client, territory, capability, event
  (`received`, `completed` or `refused`), HTTP status, the SHA-256 of the
  request body and a timestamp. It holds no tokens, secrets
  or delivery contents.
- **Purpose:** let a grid operator deliver E66 and calculated values for one
  territory without installation-wide admin access, and trace each delivery
  attempt to a credential.
- **Owner:** the LEG operator issues credentials; the utility rotates and
  revokes its own.
- **Sensitivity:** operational security metadata of a business account.
- **Resident-visible:** no.
- **Consent gate:** not applicable; admin token and utility session apply.

## store/referral

- **Tables:** `referrals`, `street_stats`
- **Holds:** invite edges (`referrer_id`, `referred_building_id`),
  aggregated street counts.
- **Purpose:** organic growth; the street leaderboard.
- **Owner:** the LEG community (aggregate) / the referrer (edge).
- **Sensitivity:** derived personal data.
- **Resident-visible:** the leaderboard is resident-visible and
  consent-gated (inner join on `share_with_neighbors`, pinned by #518).
- **Consent gate:** applies. `street_stats` currently has no readers or
  writers - deletion candidate (see `docs/consent-gate-audit.md`).

## store/document

- **Tables:** `leg_documents`, `community_documents`
- **Holds:** generated formation documents and signing status
  (`deepsign` references). Superseded local bundles retain their signed PDFs and
  manifests as history; current-bundle listing, signing and VNB packaging exclude them.
- **Purpose:** the LEG's founding and membership paperwork.
- **Owner:** the LEG.
- **Sensitivity:** legal/personal (member names in documents).
- **Resident-visible:** own community's documents.
- **Consent gate:** membership-gated, not neighbour-gated.

## store/formation

- **Tables:** `communities`, `community_members`, `community_role_events`
- **Holds:** the LEG record (`community_id`, `name`, `status`,
  `distribution_model`, dual-control policy), memberships (`role`,
  `access_roles`, `status`, `invited_by`), and append-only role changes.
- **Purpose:** LEG formation and membership lifecycle.
- **Owner:** the LEG (its members).
- **Sensitivity:** membership personal data; member aggregates shown to
  members are consent-gated (`fetch_community_with_members`,
  `fetch_user_communities`, pinned by #518).
- **Resident-visible:** to members of the community.
- **Consent gate:** applies to member-visible aggregates.

## store/formation_activation

- **Tables:** `communities`; reads source attachments from `correspondence_log`.
- **Holds:** `vnb_start_confirmation` with the incoming correspondence ID,
  SHA-256, VNB reference, confirmed start date, recording and activating actors,
  and UTC audit times; also sets `dso_approved_at` and `activated_at`.
- **Purpose:** two explicit transitions from submitted formation to confirmed
  start and active operation. A transport receipt never activates the LEG.
- **Owner:** the LEG.
- **Sensitivity:** community references, actor identifiers and linked evidence.
- **Resident-visible:** private community views; only a current confirmed
  administrator can record the evidence or activate. Other members' visibility
  still follows `share_with_neighbors`.
- **Retention:** the existing community record and correspondence attachment
  have no automated expiry. These operations add no cleanup or retention period.

## store/formation_documents

- **Tables:** none of its own (writes `leg_documents` atomically).
- **Holds:** one LEG's generated document bundle and rendered participant
  manifest (see store/document).
- **Purpose:** atomic multi-document persistence during formation. A completed
  local simulation bundle can be superseded only when its participant manifest
  changed, every original local receipt is present, and no submission exists.
  Replacement preserves old evidence and requires fresh participant signatures.
- **Owner:** the LEG.
- **Sensitivity:** legal/personal.
- **Resident-visible:** own community.
- **Consent gate:** membership-gated.

## store/formation_signatures

- Tables: `leg_signature_receipts`; reads `leg_documents`, including its
  `participant_manifest`, and the current community membership and consent rows.
- Holds: community and participant IDs, the exact PDF-bundle fingerprint,
  provider name, receipt evidence and creation time. Each document's manifest
  retains the names, addresses, roles and building IDs rendered in that draft.
- Purpose: bind one signature receipt to the reviewed documents and participant
  set. Completion requires every current confirmed, verified, consenting signer.
  Changed participants require new drafts. Sandbox receipts are explicitly
  synthetic and have no legal effect.
- Owner and access: the LEG. Only a current eligible participant can read the
  bundle or record their own receipt. Document downloads use ordinary membership
  checks; a neighbour-discovery grant alone gives no document access.
- Sensitivity: private identity and contract evidence. It stays within each LEG,
  is never sold and is never aggregated for third parties.
- Retention: community or participant deletion cascades receipt rows. Scratch
  village reset and expiry remove the entire private database and documents.
  Existing contract and audit retention rules otherwise remain unchanged.

## store/correspondence

- **Tables:** `correspondence_log`
- **Holds:** the shared journal (`direction`, `channel`, `counterparty`,
  `subject`, `notes`, `attachment_filename`) per community.
- **Purpose:** the LEG's common in/out record with the VNB and authorities.
- **Owner:** the LEG collectively.
- **Sensitivity:** business correspondence with personal traces.
- **Resident-visible:** to members of the community.
- **Consent gate:** membership-gated.

## store/vnb_exchange

- **Tables:** `vnb_submission_cases`, `vnb_mutation_cases`,
  `vnb_mutation_events`
- **Holds:** versioned contract and capability snapshots, immutable payload
  fingerprints, lifecycle state, actors, timestamps, private handover packages,
  VNB responses and append-only mutation evidence.
- **Purpose:** idempotent, auditable formation and membership exchange without
  coupling the LEG record to one transport.
- **Owner:** the LEG.
- **Sensitivity:** legal, personal and operational. Ordinary case reads exclude
  private package and response bytes.
- **Resident-visible:** only to authorized community members.
- **Consent gate:** membership and explicit workflow capability.

## store/workspace_attention

- **Tables:** reads `billing_periods`, `invoices`, `invoice_lifecycle_events`,
  `invoice_delivery_jobs`, `invoice_queries`, `bank_statement_entries`,
  `bank_statement_imports`, `vnb_submission_cases`, `vnb_mutation_cases`,
  `community_members` and `buildings`. It creates no tables.
- **Returns:** counts and a destination per task. Overdue invoices can also
  contribute a total, and the next payment can contribute a due date.
- **Purpose:** show the signed-in operator what needs attention in their LEG.
- **Owner:** the LEG.
- **Sensitivity:** private billing and operational data. The approval check
  uses membership and sign-in addresses without including them in task results.
- **Access gate:** confirmed membership in the selected LEG and the capability
  for each task. Approval tasks also depend on dual control when enabled.

## store/dashboard_profile

- **Tables:** none of its own; it is the seam for the resident's
  self-service writes to `buildings` and `consents`.
- **Holds:** updates `annual_consumption_kwh`, `potential_pv_kwp`,
  `share_with_utility`, `share_with_neighbors`, `preferred_locale`.
- **Purpose:** the resident's own profile and consent changes.
- **Owner:** the resident.
- **Sensitivity:** personal + energy.
- **Resident-visible:** own data only.
- **Consent gate:** writes the values the gate reads.

## store/token

- **Tables:** `tokens`
- **Holds:** single-use tokens (`token_type`: verification, unsubscribe,
  magic link) hashed, with expiry.
- **Purpose:** one-time links for verification, unsubscribe and login.
- **Owner:** the platform for the resident.
- **Sensitivity:** auth data (hashed at rest).
- **Resident-visible:** no.
- **Consent gate:** none.

## store/access_token

- **Tables:** `dashboard_access_tokens`, `municipality_access_tokens`
- **Holds:** hashed, single-use dashboard and municipality access tokens
  (`token_hash`, `expires_at`, `used_at`).
- **Purpose:** passwordless session establishment.
- **Owner:** the platform for the resident/Gemeinde.
- **Sensitivity:** auth data (hashed at rest).
- **Resident-visible:** no.
- **Consent gate:** none.

## store/analytics

- **Tables:** `analytics_events`
- **Holds:** event log (`event_type`, `building_id`, `data` JSONB) and
  aggregate counts.
- **Purpose:** product analytics for the platform operator.
- **Owner:** the platform.
- **Sensitivity:** pseudonymous usage data tied to `building_id`; no meter
  data, no billing data.
- **Resident-visible:** no.
- **Consent gate:** none (never feeds a resident-visible surface).

## store/tenant

- **Tables:** `white_label_configs`, `webhooks`
- **Holds:** per-territory white-label config (names, colours,
  `solar_kwh_per_kwp` override, PLZ ranges) and webhook endpoints.
- **Purpose:** multi-territory deployment configuration.
- **Owner:** the platform / the territory operator.
- **Sensitivity:** configuration, not personal.
- **Resident-visible:** branding only.
- **Consent gate:** none.

## store/schema_migrations

- **Tables:** `openleg_schema_revision`
- **Holds:** one row per migrated schema with the schema revision the last
  migration applied and whether extended locales are enabled.
- **Purpose:** lets `python -m db_migrate` run DDL as the owner role and lets
  a data-only runtime login confirm the schema is current before serving.
- **Owner:** the platform / the database operator.
- **Sensitivity:** configuration, not personal.
- **Resident-visible:** no.
- **Consent gate:** none.

## store/api_client

- **Tables:** `api_clients`, `api_usage`
- **Holds:** public API clients (`client_id`, hashed `client_secret`) and
  per-call usage counters.
- **Purpose:** authenticated public API access and metering of it.
- **Owner:** the platform / the API consumer.
- **Sensitivity:** credentials (hashed at rest), usage volumes.
- **Resident-visible:** no.
- **Consent gate:** none.

## store/operator_api

- **Tables:** `operator_api_clients`, `operator_api_usage`, `operator_events`,
  `operator_webhook_deliveries`
- **Holds:** community-scoped hashed API tokens, explicit capabilities,
  endpoint usage, lifecycle-event payloads and delivery outcomes.
- **Purpose:** private operator integration with bounded, observable webhook
  delivery. Scoped outbox reads expose event identities even when no webhook
  receiver is configured.
- **Owner:** the LEG administration that created the credential.
- **Sensitivity:** credentials and private LEG workflow facts. API tokens are
  hashed and never returned after creation or rotation.
- **Resident-visible:** no; credential administration is restricted to a
  confirmed LEG administrator.
- **Consent gate:** none; tenant scope and explicit capabilities are mandatory.

In the disposable village only, `sandbox_operator` records the actual signed
delivery body, signature, verification and simulated HTTP result in private
`operator-captures` files. Only the current community administrator can read
them. The receiver verifies delivery ownership through the ordinary store seam;
the dispatcher claims only that community's outbox. Credentials remain under
the ordinary one-time disclosure contract and are absent from capture files.
Reset, discard and expiry remove the entire capture directory and database.

## store/registry

- **Tables:** `leg_registry`
- **Holds:** registered LEGs (`community_name`, `kanton`, `plz`, member
  count, `verified` status), private contact email and `preferred_locale`
  for verification reminders.
- **Purpose:** the public LEG directory and federation verification.
- **Owner:** the LEG (it registers itself).
- **Sensitivity:** published business facts and private business contact data.
- **Resident-visible:** directory fields are public; contact email and language
  stay out of public API responses.
- **Public HTML:** `read_public_registry` selects only published public fields,
  publication dates and ownership/freshness status. Contact addresses, capability
  tokens, moderation notes and internal identifiers are excluded in SQL. Reads
  distinguish unavailable storage from an empty page. Pagination is bounded to
  25 entries per page and 10,000 pages; the existing API contract is unchanged.
- **Consent gate:** none.

## store/ops

- **Tables:** `lea_reports`, `ops_snapshots`
- **Holds:** autonomous job reports (`job_name`, `summary_text`, `status`)
  and operational snapshots (`source`, `category`, `status`,
  `summary_text`, `payload`).
- **Purpose:** operator diagnostics.
- **Owner:** the platform operator.
- **Sensitivity:** operational; payloads must never contain metering-point
  identifiers (pinned by import-script masking tests).
- **Resident-visible:** no; admin-gated.
- **Consent gate:** none.

## store/ranking

- **Tables:** none (reads the ranking snapshot files).
- **Holds:** league placements derived from public profile data.
- **Purpose:** the municipality ranking panel.
- **Owner:** platform, from public data.
- **Sensitivity:** public.
- **Resident-visible:** yes, public by design.
- **Consent gate:** none.

## store/municipality

- **Tables:** none of its own (serves the Gemeinde onboarding flows over
  `municipality_profiles` and `municipality_access_tokens`).
- **Holds:** Gemeinde onboarding state and its access tokens.
- **Purpose:** Gemeinde self-service onboarding.
- **Owner:** the Gemeinde.
- **Sensitivity:** business contact data.
- **Resident-visible:** no.
- **Consent gate:** none.

## store/invoice_query

- **Tables:** `invoice_queries`, `invoice_query_messages`, `invoice_query_events`.
- **Holds:** invoice-scoped questions, replies, and append-only status history.
- **Sensitivity:** private billing correspondence; operator API projections omit messages and attachments.
- **Resident-visible:** only to the invoice owner; operator access is community-scoped.

## store/operator_api

- **Tables:** `operator_api_clients`, `operator_api_usage`, `operator_events`, `operator_webhook_deliveries`.
- **Holds:** hashed credentials, capabilities, request timestamps and endpoints for hourly budgets, minimal signed events, and delivery state.
- **Usage retention:** `claim_usage` deletes the requesting client's `operator_api_usage` rows outside the last hour before checking its budget, in the same transaction. Cleanup also commits for a 429 response. Idle or revoked clients retain rows until another budget check or credential deletion; there is no scheduled usage cleanup.
- **Sensitivity:** private operational integration data; tokens are never stored recoverably.
- **Resident-visible:** no.

## store/operator_operations

- **Tables:** reads operational domain tables and writes `operator_action_idempotency`.
- **Holds:** stable idempotency responses for scoped case and payment actions.
- **Sensitivity:** private operational data; read models redact invoice snapshots, correspondence, and source evidence.
- **Resident-visible:** no.

## store/advisories

- Tables: `advisory_catalog`, `advisory_revisions`, `advisory_publications`,
  `advisory_review_policies`, `advisory_source_reviews`,
  `equipment_advisory_actions` (DDL in `store/advisories.py`).
- Catalog holds public-source URLs, publisher/revision/publication date,
  manufacturer/model names and explicit aliases, firmware bounds/profile,
  remedy text/links, withdrawals and correction notes. Content revisions and
  publication approvals are append-only. Approval binds an exact SHA-256 digest,
  named reviewer and review date; reviewer identifiers are private admin data.
- Source policy holds a private named review owner, bounded cadence, public
  scope description, exact covered source URLs and enabled state. New policy
  versions require their own complete successful manual source review. Review
  events retain failures and latest successful review dates. No feed or
  continuous collection is implemented.
- Owner evidence holds equipment/advisory/revision references, the exact saved
  manufacturer/model/firmware context and digest, acknowledgement, owner-declared
  remedy state, dated evidence and optional private note. It does not verify a
  remedy or change firmware matching.
- Access: catalog administration requires `X-Admin-Token`, including reads of
  reviewer identities. URL/form credentials are rejected. Equipment matches,
  acknowledgements and remedy notes require the current verified equipment
  owner's dashboard session. LEG administration, neighbour consent, telemetry
  grants and admin catalog credentials grant no equipment access.
- Output: owners receive published source facts, reasons, coverage/dates and
  source status. Drafts and private maintainer identifiers are omitted. Text is
  escaped; only validated public HTTPS documentation links are accepted. Every
  owner/admin response uses no-store and no-referrer headers.
- Purpose: private installation review with an installer. No external notices,
  firmware installation, settings changes or attack detection.
- Deletion: equipment/profile deletion cascades to all private owner action
  rows. Public source revisions, approvals and source-review history remain
  independent of registration deletion. Catalog/audit expiry is not implemented.

## sandbox_seed

- File: each private village's `fixture.json`.
- Holds: fictional scenario metadata and the original demo households' generated
  registration identities. These are opaque references, not login credentials.
- Purpose: bind demo persona shortcuts to the original registrations, so a
  deleted and recreated building ID cannot inherit a persona.
- Access: private worker/gateway files only; never accepted from a browser.
- Retention: unchanged through worker reloads and individual profile deletion;
  removed with the village on reset, discard, expiry or scratch shutdown.

## store/verein

- `verein_applications`, member records, CHF 50 dues, receipts and requests hold
  private association administration. Events and notification records preserve
  decisions and actual delivery evidence. Profile deletion does not cascade into
  this separate association domain.
- Reviewers have individual scrypt password hashes, hashed expiring sessions and
  current revocation checks. Applicant confirmation/access credentials are hashed
  and expire. Real access remains gated on actual setup and privacy review.
- Reviewed retention rules remain required before collection of actual applicant
  data. No automated association retention horizon is asserted by this code.

## store/verein_meetups

- `verein_meetups` contains draft/public occurrence content and separately
  approved notes. `verein_meetup_revisions` keeps private content/approval history
  and the authorising reviewer. Public projection excludes drafts, reviewer
  identities and approval references. Calendar output excludes notes and joining
  links. No attendance record, member inference or recording is collected.
- No automated retention horizon is asserted. Withdrawal changes publication
  without deleting the private revision history.

## store/verein_finance

- `verein_finance_reports` keeps immutable private CSV-derived account/fund
  balances, source references, independence assessments, commitments, preparation
  and independent review identities/evidence. It stores the separately redacted
  public snapshot and version/correction history. These are association finances,
  not LEG electricity invoices or bank payment execution.
- `verein_finance_sources` privately maps canonical source IDs to quarters and
  random stable public booking UUIDs. Source IDs may contain counterparty or
  provider details; no public read selects them or the private report input.
- Access: individually provisioned current board sessions. The preparer cannot
  publish their own report. Public reads select only independently approved
  snapshots with totals, fund summaries, four reviewed purposes and redacted
  evidence codes. Personal data in free text requires actual redaction review.
  Public donor recognition remains a separate opt-in decision.
- Retention: prior published versions and private traceability remain. No
  automated financial retention horizon or statutory audit is asserted. Actual
  source access, scope approval, redaction and retention must be reviewed before
  importing real finances. No account or fixture balance is seeded in production.

## store/verein_payments

- `verein_payment_profiles` keeps immutable recipient versions, private bank and
  address evidence references, preparation/review identities, actual QR review
  evidence and withdrawal metadata. It contains no bank login credentials or
  outgoing payment authority. No fixture recipient is seeded by initialization.
- Access: active individually provisioned board accounts. A different authorised
  person must approve the latest recipient candidate after actual bank, address
  and QR checks. Public reads select only recipient payment fields from the most
  recent approved version, excluding private evidence and reviewer identities.
- Withdrawal disables that recipient without falling back to an older account.
  Payment pages and files use no-store. Historical recipient versions remain
  private for traceability; no automated retention horizon is asserted. Account
  opening, signing mandates, actual source verification and privacy review remain
  external prerequisites.

## store/agent_confirmation

- **Tables:** `agent_confirmation_requests`.
- **Holds:** community and originating credential, canonical VNB payload,
  command, fingerprint, adapter, preview, actor snapshot, request state,
  expiry timestamp, confirming building identity and safe completion result.
- **Purpose:** durable human confirmation before an agent can create a VNB case,
  package or delivery. Formation uses fingerprint identity; membership uses
  `mutation_id`. Expiry changes state after 72 hours and emits an event.
- **Owner:** the LEG.
- **Sensitivity:** private participant identifiers and membership facts. The
  dashboard shows only the action, recipient, fingerprint and necessary summary;
  API responses do not expose canonical payloads.
- **Resident-visible:** only to the community administration.
- **Consent gate:** confirmed community administration and dashboard CSRF for
  confirmation; originating credential activity and capability are rechecked.
- **Retention:** expiry retains the immutable request and attribution for replay
  and audit. This migration does not add automatic deletion.

## store/vnb_process_directory

- **Tables:** `vnb_process_entries`, `vnb_process_facts`, `vnb_process_links`.
- **Holds:** one entry per VNB with its name and optional ElCom operator name;
  append-only fact versions with kind, value, source (URL, admin note or the id
  of a contact case an admin applied the fact from), observation date, verification status, recording admin grant
  and time; at most one entry link per LEG (`community_id`).
- **Purpose:** the OpenLEG team's private record of how each VNB runs LEG
  registration, so the team knows what it knows and how sure it is.
- **Owner:** the OpenLEG operator.
- **Sensitivity:** business process facts a VNB has not agreed to publish. Admin
  notes can name a VNB contact. No resident data.
- **Resident-visible:** only to community administrators of a linked LEG, who
  see the VNB name and each fact kind's current value, observation date and
  verification status in their LEG workspace's formation view. Session-only
  OpenLEG admin pages read and write everything else. No public page, public
  API, sitemap, site search, registry page or community archive export reads
  it.
- **Consent gate:** none. The admin pages need the OpenLEG admin browser
  session, and their writes the CSRF token. The formation view needs a member
  session with the community administrator role in the linked LEG and shows
  only that LEG's current facts, read-only.
- **Retention:** no automatic deletion. Fact versions are never changed or
  deleted, so earlier versions stay readable. Community deletion removes that
  LEG's link.

## store/oauth

- Tables: `oauth_codes`, `oauth_grants`, `oauth_refresh_tokens`.
- Holds: hashed codes and access tokens, client and administrator building
  identities, exact redirect URI, PKCE challenge, resource, community and
  delegated capabilities. Grant IDs reference their agent operator credential.
- Purpose: one-use code exchange and per-request MCP authorization. Only a
  confirmed administrator can delegate for their community; the authenticated
  sidecar receives introspection results and a separate downstream credential.
- Sensitivity: private authentication records. No plaintext bearer tokens are
  stored. The app derives downstream credentials using a separate secret key.
- Visibility: no resident or neighbour output, no analytics. Consent uses the
  administrator session and CSRF protection, not neighbour sharing consent.
- Retention: redeemed codes are deleted atomically. Unredeemed codes become
  unusable after 60 seconds but remain stored until maintenance removes them.
  Access tokens become unusable after 300 seconds. Grant records remain for
  administrator review; deleting their operator credential cascades to its grant
  and refresh hashes. Refresh rows contain only a token hash, grant foreign key,
  creation/expiry timestamps and consumed timestamp. Their client, community,
  resource and scope bindings come from the grant. An absolute 30-day family
  expiry survives rotation. Consumed hashes remain for replay detection; no
  scheduled cleanup exists. Do not remove consumed hashes while a family is
  usable. Revoked/expired rows remain until credential deletion or maintenance.
  Grant last-use records successful introspection or refresh, not tool success.
  Only confirmed community administrators see the safe grant projection.
  Revocation disables the grant and downstream credential in one transaction.
