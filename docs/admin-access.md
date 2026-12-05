# Admin access

Open `/admin/login` and enter the configured `ADMIN_TOKEN` to use the operations
page, registry moderation and public data review. The browser exchanges the credential through the
`X-Admin-Token` header. It never places the credential in a URL or cookie.

The browser session lasts 15 minutes. Changing or removing `ADMIN_TOKEN` revokes
existing admin sessions. Moderation, public data review and logout forms require the session's CSRF
token. Admin responses use `Cache-Control: no-store`.

API clients continue to send `X-Admin-Token` on every request. The browser session
does not authorize machine API endpoints. Query-string and form-body credentials
are rejected.

## Municipality dashboard access

Municipalities request dashboard access at `/gemeinde/onboarding`. Open
**Anfragen für Gemeindezugang** from `/admin/ops` to review pending requests.
Verify the claimant's authority through a known municipal contact before
approving the request. Multiple people can apply for the same municipality.
Approve one request per municipality and reject any invalid requests. The system
sends the approved address a single-use dashboard link. The claimant can request
another at `/gemeinde/dashboard`. Reviews record the admin grant identity and
review time. The shared credential represents the operator role.

**Release step.** After deployment, an operator reviews and approves legitimate
existing claims. The migration moves existing municipality email addresses into
the review queue and invalidates the previous dashboard links and sessions.
