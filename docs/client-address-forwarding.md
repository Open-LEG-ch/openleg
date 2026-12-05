# Client address forwarding

How the app decides which network address a request came from, what the
shipped Compose deployment enables, and how to recover a deployment that
must not trust a proxy.

## App default: direct connections

The app reads `OPENLEG_TRUSTED_PROXY_HOPS`. Unset, it defaults to `0`: every
request is treated as coming directly from the connecting peer, and
`X-Forwarded-For` headers are ignored. This is the safe default for an app
exposed without a reverse proxy.

Validation is strict at startup. Only `0` and `1` are accepted; an empty
value, whitespace, or anything else refuses to start the app.

## Compose default: one private Caddy hop

The shipped `docker-compose.yml` sets

    OPENLEG_TRUSTED_PROXY_HOPS=${OPENLEG_TRUSTED_PROXY_HOPS-1}

The `-` syntax without a colon means the default `1` applies only when the
variable is unset. An explicitly empty value still reaches the app and fails
startup.

In mode `1` the app trusts one proxy hop and takes the client address from
`X-Forwarded-For`. The shipped Caddyfile reverse-proxies `flask:5000` and
writes the actual client IP into that header, ignoring any
`X-Forwarded-For` an untrusted client sent.

Enable this mode only when both conditions hold:

- exactly one known Caddy instance is the last hop in front of the app;
- the Flask container is unreachable from untrusted clients. It publishes no
  ports and shares only the private Compose network with Caddy.

A CDN, a second proxy in front of Caddy, or an exposed backend is not
covered. The app accepts only 0 or 1, so a longer chain cannot be expressed.

## What ProxyFix does and does not do

The app uses the standard Werkzeug `ProxyFix` middleware with `x_for=1` and
no other header enabled: it does not trust `X-Forwarded-Proto`,
`X-Forwarded-Host`, `X-Forwarded-Port`, or `X-Forwarded-Prefix`. `ProxyFix`
rewrites `REMOTE_ADDR` from the header you tell it to trust; it does not
authenticate the peer that sent the header. The safety of mode `1` rests
entirely on the network position above.

## What does not change

IP limits use the resolved client address in both modes.

## Public mail requests

The public mail routes share a recipient quota of 3 delivery attempts per
hour and 8 per day, using fixed windows. This applies across tenants and
client IPs. The limits cover these POST routes:

- `/unsubscribe`
- `/dashboard/access/request` and `/gemeinde/access/request`
- `/utility/login` and `/utility/register`
- `/api/register_anonymous`, `/api/register_full` and `/api/register_interest`
- `/verein/mitglied/zugang` and `/verein/beitreten`

The routes still apply their IP limits. Both utility routes also enforce 5
requests per minute per IP. After validation, intake scrubs expired jobs and
appends a row to `scheduled_emails` without looking up the recipient or
matching pending requests. All public mail routes share a bound of 20 pending
jobs per client IP, using the same resolved address as the rate limiter.
Each database schema also has a safety cap of 2,000 pending public jobs.
Jobs queued before source tracking count toward the schema cap. At either cap,
intake keeps the existing jobs and returns the same acknowledgement.

`/api/cron/process-emails` also scrubs pending jobs older than 24 hours. It
coalesces identical pending lookup-only requests by recipient, purpose and
locale, then processes up to 20 ready public jobs in scheduled order.
Submissions with form data stay separate. The worker resolves the recipient,
reserves quota and issues links. Dashboard access and deletion include all
matching links in one email.

The worker claims the dispatch before handing the message to SMTP. Once SMTP
accepts the message, the worker records it as sent even if QUIT fails.
A disconnect during DATA without a final reply or a claim left behind by a
crash records an unknown delivery outcome and stops retries. The link already
issued remains valid until its usual expiry or replacement.

The recipient quota key is an HMAC-SHA-256 of the validated, lowercased
address. Unicode addresses use PostgreSQL's `LOWER`, as in account lookups.
Plus-tags remain part of the address. Verein also applies the same limits to the
application's case-folded identity so variants for one application share a budget.

Flask-Limiter stores the counters in Redis. Workers sharing Redis must use the
same `SECRET_KEY`. Rotating `SECRET_KEY` resets the effective counters. If Redis
triggers Flask-Limiter's in-memory fallback, each process using the fallback
has its own 3-per-hour and 8-per-day budget. If the dispatch worker cannot
reserve quota on its selected backend, it retries the job through the queue.

The Lua reservation uses keys that span Redis Cluster slots. OpenLEG deploys
standalone Redis. A cluster deployment would need a shared hash tag for all
keys in a reservation.

Eligible, unknown, confirmed and quota-limited addresses receive the same
acknowledgement. The worker drops ineligible or capped first attempts without
creating links. Preparation failures return reserved quota. Each SMTP attempt
uses one reservation, including failures. The queue retries definite failures up
to three total attempts. A retry blocked by quota waits an hour before the next
check, for up to a day from intake. Workers log the purpose and discard the
recipient, intake payload and client IP when the job finishes. Rate-limit
response headers describe the IP quota.

### Building registration response

`POST /api/register_anonymous` and `POST /api/register_full` keep the legacy
`verification_email_sent: true` field on successful responses. It acknowledges
acceptance of the registration and carries no delivery status. Display the
localized `message` for confirmation and retry instructions. The worker saves
the pending registration before preparing a confirmation link. The public
response carries a null `referral_link`. Users can get a referral link from
their dashboard after signing in. Both routes are
outside the versioned public read API in `docs/openapi/public-v1.json`.

## Evidence scope

`tests/test_proxy_client_identity.py` drives the real application factory.
In mode `0` a forged `X-Forwarded-For` is ignored and rate limits key on the
peer address; in mode `1` two clients behind one Caddy-shaped hop keep
separate rate-limit buckets. An isolated loopback run of Caddy 2.11.7 in
front of Gunicorn confirmed the split (mode `0`: 200/200/429/429 across two
clients; mode `1`: 200/200/429/200) and that Caddy replaced forged header
values with the real source addresses (127.0.0.2, 127.0.0.3). This is not a
claim about live production, TLS termination, or multi-worker deployments.
Parent issue 557 keeps the live-chain, traffic, and owner-acceptance work.

## Recovery: direct mode in Compose

If a deployment cannot guarantee the private-backend precondition, set

    OPENLEG_TRUSTED_PROXY_HOPS=0

in the deployment environment, not by editing the compose file, and
recreate the Flask service so it starts with the updated environment:

    docker compose up -d --force-recreate flask

A plain restart of the existing container keeps the old environment, so a
Compose environment change requires a recreate. Mode `0` restores direct
peer keying and the single shared rate-limit bucket. No image or database
restore is involved.

Production promotion of either mode is owned by private operations.

## References

- [Flask guide: running behind a proxy](https://flask.palletsprojects.com/en/stable/deploying/proxy_fix/)
- [Werkzeug ProxyFix middleware](https://werkzeug.palletsprojects.com/en/stable/middleware/proxy_fix/)
- [Caddy reverse_proxy directive](https://caddyserver.com/docs/caddyfile/directives/reverse_proxy/)
