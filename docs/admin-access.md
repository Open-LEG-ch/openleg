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

### Website change reports

The website monitor, an internal job, reports changes on VNB pages that describe
the LEG process. Each report opens a contact case with the **Website-Änderung**
topic in the case queue. A report never changes the directory. An admin who
confirms the change applies it from the case page, with the case as its source.

The monitor sends `POST /api/internal/website-changes` with the
`X-Internal-Token` header and a JSON object:

| Field | Required | Rule |
|---|---|---|
| `vnb_name` | yes | Text, 1 to 200 characters |
| `page_url` | yes | `http` or `https` URL with a valid host name and port, at most 500 characters, no user name or password |
| `observed_at` | yes | ISO 8601 date and time with `Z` or a `±hh:mm` offset, at most 5 minutes in the future |
| `content_fingerprint` | yes | 8 to 128 characters from `A-Z a-z 0-9 : _ + / = . -`, for example `sha256:<hex>` |
| `summary` | yes | Short excerpt or summary of the change, 1 to 2000 characters |
| `entry_id` | no | Integer ID of an existing VNB process entry |

Other fields are refused. Answers:

- `201 {"ok": true, "created": true, "reference": "..."}`: a new case.
- `200 {"ok": true, "created": false, "reference": "..."}`: a case for the same
  `page_url` and `content_fingerprint` already exists. Resending is safe.
- `400 {"error": "invalid_report", "field": "..."}`: a missing, unknown or
  malformed field.
- `400 {"error": "unknown_entry", "field": "entry_id"}`: no such entry.
- `422 {"error": "personal_data", "field": "..."}`: the name, summary,
  fingerprint or URL holds an email address or phone number. Dates and times
  are not read as phone numbers. In the URL, query values and the fragment are
  checked after decoding. In the path, an international number (`+41…`,
  `0041…`, also spread over segments as `/+41/44/123/45/67`), a national
  number written with separators (`044-123-45-67`) and
  any number after a segment such as `/tel/` count; a bare run of digits such
  as a document number (`/docs/0441234567.pdf`) does not. Phone links
  (`tel:`, `wa.me/…`, WhatsApp `phone=`) and query fields such as `phone=` or
  `tel=` count with bare digits too. Website change
  cases hold no personal data; leave contact details out of the summary.
- `403` without a valid internal token, `404` when contact cases are off
  because AgentMail sending is not configured.

The case has no submitter email, so no confirmation is sent and the case page
has no reply form. It follows the contact case retention: once closed for 12
months and cited by no fact, it is purged, and a later report for the same page
and fingerprint opens a new case.
