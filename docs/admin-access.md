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

## VNB process directory

Open **VNB-Prozessverzeichnis** from `/admin/ops` to keep one private entry per
VNB. An entry has the VNB name and, where known, its ElCom operator name. For each
fact kind (filing channel, digital filing, digital signature, SDAT capability, SDAT
channel, shared portal, contact page) record a value, a source URL or admin note,
the observation date and a verification status. Saving a fact adds a new version;
earlier versions stay on the entry page.

Link a LEG to its VNB's entry by entering the LEG ID on the entry page. A LEG has
at most one link; a new link replaces the old one. The link is never inferred from
the municipality.

Community administrators of a linked LEG see the entry's VNB name and the current
version of each fact, with its observation date and verification status, in the
formation view of their LEG workspace. Sources, admin notes, the ElCom operator
name and earlier versions stay on the admin pages. Members without the
administrator role see nothing; an administrator of a LEG without a link sees a
note that its VNB process has not been recorded yet.

The directory pages accept only the admin browser session, not the
`X-Admin-Token` header alone. Apart from that formation view, no page, API,
sitemap, site search, registry page or community archive export reads the
directory.
