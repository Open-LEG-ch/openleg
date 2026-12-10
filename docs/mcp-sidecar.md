# Local MCP sidecar

The separate `mcp_sidecar` process exposes tools over Streamable HTTP at `/mcp`.
The input schema for `list_billing_periods` comes
from `listPeriods` in `docs/openapi/operator-v1.yaml`. It declares `billing.read`
and `readOnlyHint`, and returns the operator API's `items` and `next_cursor`.
Cross-community calls return the tool error `not_found`.

`respond_invoice_case` maps to `respondInvoiceCase` with `cases.mutate`.
Supply `community_id`, `case_id`, `message`, `status` (`acknowledged` or
`resolved`) and `idempotency_key`. Set `dry_run: true` to validate without
business writes. Reuse that key with the same payload for the real call;
replays return `replayed: true`. This tool has `readOnlyHint: false`,
`destructiveHint: true` and `idempotentHint: true`. It returns transition
metadata, without case messages. See [the operator contract](operator-operations-api.md#invoice-case-previews-and-mcp).

Install `requirements-mcp.txt` in a separate Python 3.11 environment. For tests,
The development locks include it; Flask's runtime requirements do not.

For a static-token local tracer, run Flask on port 5000, then:

```sh
pip install -r requirements-mcp.txt
OPENLEG_MCP_ENABLED=true OPENLEG_MCP_DEV_STATIC=true OPENLEG_OPERATOR_ORIGIN=http://127.0.0.1:5000 OPENLEG_APP_ORIGIN=http://127.0.0.1:5000 python -m mcp_sidecar
```

The standalone listener binds to `127.0.0.1:8000` in dev-static mode and
`0.0.0.0:8000` in OAuth mode.
`OPENLEG_MCP_BIND_HOST` overrides the bind address; in dev-static mode the
process refuses any address other than `127.0.0.1`, `::1` or `localhost`.
The Compose overlay runs in OAuth mode and sets
it to `0.0.0.0` inside the container so Caddy can connect; only Caddy publishes
a host port, bound to loopback. Host and Origin checks do not restrict which
network clients can reach the listener.

The process refuses to start unless `OPENLEG_MCP_ENABLED=true`. The configured
origin must contain only a scheme, host and optional port. Requests use the
fixed API paths, ignore proxy environment variables and never follow redirects. Do not give this process
database environment variables or the Flask `.env` file.
Connect to `http://127.0.0.1:8000/mcp` with an `Authorization: Bearer olk_…`
header on every request. Static mode requires loopback for both processes.

Compose uses OAuth. Register the exact callback URL of your MCP host and
create an introspection secret, then start Flask with the overlay as well:

```sh
export OPENLEG_MCP_ENABLED=true
export OPENLEG_OAUTH_INTROSPECTION_SECRET="$(python -c 'import secrets; print(secrets.token_urlsafe(48))')"
export OPENLEG_OAUTH_DOWNSTREAM_KEY="$(python -c 'import secrets; print(secrets.token_hex(32))')"
export OPENLEG_OAUTH_CLIENTS='{"host":{"name":"Local MCP host","redirect_uris":["http://localhost:6274/oauth/callback"]}}'
docker compose -f docker-compose.yml -f compose.mcp.yml --profile mcp up --build flask mcp mcp-proxy
```

Configure your host with client ID `host` and its registered redirect URI.
Connect to `http://localhost:8081/mcp`. Sign into the dashboard at
`http://localhost:8081` before approving consent. Caddy routes OAuth discovery,
authorization and resource metadata through that origin. The sidecar shares
Flask's network namespace so its internal HTTP connection stays on loopback;
it receives no database credentials. Keep the introspection secret stable
across restarts of these services. Stop the optional services to remove MCP.

Production enablement remains in `openleg-ops` after the #838 readiness gate.

## Release version

`serverInfo.version` reports `OPENLEG_RELEASE_TAG`, the same runtime value
operations give the app (see `release_identity.py`). Without it the sidecar
reports `dev`. A tag that is not a version such as `v1.2.3` stops the sidecar
at startup. The sidecar never reads the version from Git or the image.

## Host and Origin validation

DNS-rebinding protection is always enabled. Configure comma-separated allow-lists
with `OPENLEG_MCP_ALLOWED_HOSTS` and `OPENLEG_MCP_ALLOWED_ORIGINS`. Whitespace
around entries is ignored; an empty list prevents startup. Setting either
variable replaces its defaults.

The default hosts are `localhost` and `127.0.0.1`, each without a port or with
port `8000` or `8081`. Default origins are `http://localhost` and
`http://127.0.0.1` with port `8000`, `8081` or `6274` (MCP Inspector).
The Compose overlay restricts hosts to port `8081` and origins to ports
`8081` and `6274`. Caddy forwards the client's Host header to the sidecar.

For a different proxy address or Inspector port, list its exact host and origin,
including the port. Origins include the scheme and have no trailing slash.
These settings describe incoming MCP requests; `OPENLEG_OPERATOR_ORIGIN`
selects the upstream app for both public and operator routes.

The SDK rejects an unlisted Host with 421 and an unlisted Origin with 403.
A missing Origin is accepted for non-browser clients, as supported by the SDK;
Host validation still applies. The literal Origin `null` is rejected.

## Server instructions

`initialize` (and `server/discover` for clients on MCP protocol version
2026-07-28) returns short
`instructions` that hosts may pass to the model. They explain LEG, VNB and BFS
numbers, the one-community scope of a sign-in, preview and `dry_run` before
writes, that agents must not invent agreement IDs or dates, that VNB-bound
submissions wait for confirmation in the dashboard, and what
`untrusted_fields` means. The text lives in `mcp_sidecar/server.py` as
`INSTRUCTIONS`; a test keeps it under 1500 characters.

## Operator read tools

Each read operation in `docs/openapi/operator-v1.yaml` becomes one read-only
tool. `OPERATOR_READ_TOOL_NAMES` in `mcp_sidecar/server.py` names it; a new read
operation without a name there stops the sidecar at startup.

| Tool | Operation ID |
| --- | --- |
| `list_formations` | `listFormations` |
| `list_membership_mutations` | `listMemberships` |
| `list_metering_jobs` | `listJobs` |
| `list_calculated_deliveries` | `listCalculatedDeliveries` |
| `list_billing_periods` | `listPeriods` |
| `list_invoices` | `listInvoices` |
| `list_invoice_cases` | `listCases` |
| `list_payment_matches` | `listPayments` |

Renaming a tool breaks saved host allowlists and approvals, and the sidecar
keeps no aliases. Name changes go in the release notes with old and new names.

## Anonymous public tools

Initialize and list tools without a credential. The following read-only tools
take titles (`summary`), descriptions and input schemas, including parameter
descriptions, from `docs/openapi/public-v1.json`. Their names describe the task
and are mapped from the contract's operation IDs in `PUBLIC_TOOL_NAMES`
(`mcp_sidecar/public.py`). Operation descriptions in the contract are for
models and do not appear in the API reference; parameter descriptions do and
need translations in `templates/api_docs.html`:

| Tool | Operation ID | Public route |
| --- | --- | --- |
| `list_municipalities` | `get_municipalities` | `GET /api/v1/municipalities` |
| `search_municipalities` | `get_search` | `GET /api/v1/search` |
| `get_municipality` | `get_municipalities_bfs` | `GET /api/v1/municipalities/{bfs}` |
| `get_municipality_tariffs` | `get_municipalities_bfs_tariffs` | `GET /api/v1/municipalities/{bfs}/tariffs` |
| `get_municipality_solar` | `get_municipalities_bfs_solar` | `GET /api/v1/municipalities/{bfs}/solar` |
| `list_tariffs` | `get_tariffs` | `GET /api/v1/tariffs` |
| `rank_municipalities` | `get_rankings` | `GET /api/v1/rankings` |
| `get_solar_ranking` | `get_site_rankings` | `GET /api/v1/site/rankings` |
| `get_solar_ranking_changes` | `get_site_rankings_movers` | `GET /api/v1/site/rankings/movers` |

For example, call `search_municipalities` with `{"q": "Dietikon"}` or
`get_municipality_tariffs` with `{"bfs": 243, "year": 2026}`.
Address endpoints, calculators, score breakdowns, LEG potential, registry,
homepage and template endpoints are not exposed.

Public calls never forward the caller's Authorization header. They return the
public API response unchanged, including decimal strings. Operator tools remain
listed. In OAuth mode, anonymous `tools/call` requests for operator tools and
`resources/read` requests return HTTP 401 with `WWW-Authenticate` discovery
metadata and the scopes the request needs. A tool call asks for that tool's
capability, the one `tools/list` shows in `_meta["x-openleg-capability"]`. A
summary read asks for `billing.read`, `cases.read` and `formation.read`, the
three reads behind its sections. A batch asks for the union. The tool name
alone decides; arguments do not. A missing or unknown tool name, or an invalid
token, asks for every capability, so a host that signs in again can request
all of them. The consent screen still leaves write capabilities unticked.
Initialization, server discovery, tool listing,
resource and resource-template listing and public tool calls work without
Authorization. An anonymous resource listing is empty.
The same checks apply to 2025-era and 2026-07-28 clients. An invalid Authorization header
returns the same 401 even for public calls. The endpoint inspects single and
batch JSON-RPC requests and replays their exact bytes to the SDK; bodies over
1 MiB return 413. Malformed JSON is handled by the SDK. Each operator tool
checks the token's community and its own required capability before calling
upstream with the separate downstream credential. A missing capability returns
the tool error `forbidden` with structured content
`{"code": "capability_denied", "field": null, "retryable": false, "capability": "billing.read"}`,
which names the capability to request. In OAuth mode `community_id`
is optional on operator tools and defaults to the token's community; any other
community returns `not_found`. In dev-static mode it stays required, because
only the app knows a static credential's community.

Dev-static mode retains the JSON-RPC authorization error described in
[the operator contract](operator-operations-api.md#mcp-error-boundary).

Calls use the same public HTTP routes and their existing rate limits. The app
counts requests from the sidecar's upstream IP, so callers share that budget.
A 429 returns the tool error `rate_limited` with structured content
`{"code": "rate_limited", "field": null, "retryable": true, "retry_after": 60}`.
`retry_after` appears only when the upstream supplies a numeric Retry-After
delay in seconds. A 400 returns `invalid_arguments`, a 404 `not_found`, other
statuses `public_error`, and an unreachable upstream `public_unavailable`.
Upstream error text is never returned.

## Per-client public budgets

The sidecar allows 60 public tool calls per client in a fixed 60-second window.
All nine public tools share that budget, including calls with invalid arguments
and calls carrying an operator credential. Initialization and tool discovery do
not consume it. Operator tools retain their upstream per-credential budgets.

| Environment variable | Default | Meaning |
| --- | --- | --- |
| `OPENLEG_MCP_PUBLIC_CALLS` | `60` | Calls allowed per window |
| `OPENLEG_MCP_PUBLIC_WINDOW_SECONDS` | `60` | Window length from the first call |
| `OPENLEG_MCP_PUBLIC_MAX_CLIENTS` | `10000` | Maximum stored client budgets |
| `OPENLEG_MCP_TRUSTED_PROXY` | empty | Exact IP address of one trusted proxy |

Numeric settings must be positive integers. Invalid settings prevent startup.
Limits live in memory per sidecar process: restarting resets them, and multiple
processes multiply the available budget. Clients sharing an IP share a budget.
Expired entries are removed on the next public call. When the table is full,
new clients receive a rate limit until the earliest entry expires; active
budgets are never evicted to admit new addresses.

A rejected call never reaches Flask. It returns `isError: true`, text
`rate_limited`, and structured content
`{"code": "rate_limited", "field": null, "retryable": true, "retry_after": 60}`.
The delay is the remaining window rounded up to whole seconds, with the same
shape as an upstream 429.
The app's shared upstream limits still apply: enough distinct clients can
exhaust them. This local limit does not reserve upstream capacity per client.

### One trusted Caddy hop

By default the key is the connecting peer in ASGI `scope["client"]`.
The entry point disables Uvicorn's automatic proxy-header processing. If you
launch Uvicorn yourself, use `--no-proxy-headers` to preserve that boundary.

To distinguish clients behind Caddy, set `OPENLEG_MCP_TRUSTED_PROXY` to
Caddy's exact connecting IP on the sidecar network. The local Compose overlay
passes this variable through. Find the proxy's address with
`docker inspect` after starting it; recreate the sidecar with the setting.
For a persistent setup, pin the proxy address in the deployment network
configuration and update the setting if that address changes. Do not use
a hostname, CIDR, wildcard, or the public address of the proxy.

`Caddyfile.mcp` overwrites `X-Real-IP` with
`{http.request.remote.host}`, the peer Caddy actually sees. Only when the
sidecar peer matches the configured proxy does the sidecar accept that header.
It requires exactly one valid IP value; absent, malformed, duplicated, or
comma-separated values fall back to the proxy's shared budget.
`Forwarded` and `X-Forwarded-For` are never used. These addresses are never
forwarded to Flask.

Without the trusted-proxy setting, the local Caddy users share Caddy's peer
budget. This setup supports one proxy hop; adding another proxy requires a
separate trust design. Production network configuration remains in
`openleg-ops`.

## OAuth für MCP-Hosts (#847)

OAuth ist der Standard. Die Flask-App stellt einmalige Autorisierungscodes
(60 Sekunden) und opake Zugriffstokens (300 Sekunden) aus. PKCE akzeptiert
ausschliesslich S256. Registrieren Sie öffentliche Clients vorab; dynamische
Clientregistrierung gehört nicht zu diesem Ticket. Redirect-URIs müssen exakt
übereinstimmen. HTTPS ist Pflicht ausser für lokale Loopback-Adressen. Eine
HTTP-URI auf `localhost`, `127.0.0.1` oder `[::1]`, die ohne Port registriert
ist, passt auf jeden Port von 1 bis 65535. RFC 8252, Abschnitt 7.3, verlangt
das für die IP-Literale. Abschnitt 8.3 rät von `localhost` ab; OpenLEG
akzeptiert es, weil Claude Code es verwendet. Pfad und
Query bleiben exakt. Der Code bleibt an die URI mit dem verwendeten Port
gebunden.

Konfiguration der Flask-App:

- `OPENLEG_OAUTH_ISSUER=https://app.example` (Origin ohne abschliessenden Slash).
- `OPENLEG_OAUTH_RESOURCE=https://mcp.example/mcp`.
- `OPENLEG_OAUTH_CLIENTS={"host":{"name":"Mein MCP-Host","redirect_uris":["https://host.example/callback"]}}`.
- `OPENLEG_OAUTH_INTROSPECTION_SECRET`: separater zufälliger Schlüssel mit
  mindestens 32 Zeichen, identisch in App und Sidecar.

Konfiguration des Sidecars:

- `OPENLEG_MCP_ENABLED=true`.
- `OPENLEG_OAUTH_ISSUER` wie oben.
- `OPENLEG_MCP_RESOURCE` entspricht `OPENLEG_OAUTH_RESOURCE` der App.
- `OPENLEG_OAUTH_INTROSPECTION_SECRET` wie oben.
- `OPENLEG_APP_ORIGIN` (optional): Origin, unter dem Administratorinnen und
  Administratoren das Dashboard im Browser öffnen. Der Sidecar baut daraus
  absolute Bestätigungslinks. Ohne Angabe gilt der Origin des Ausstellers.
  HTTPS, HTTP nur auf Loopback. Im Dev-Static-Modus ist die Angabe für
  Bestätigungslinks nötig: Ohne sie melden Submit-Werkzeuge bei einer
  Agentenanfrage `app_origin_required`.
- `OPENLEG_OPERATOR_ORIGIN`: HTTPS-Origin der App; HTTP nur auf Loopback.
  Ist der Aussteller HTTPS und der Origin Loopback-HTTP, sendet der Sidecar
  `X-Forwarded-Proto: https` mit, wie es der TLS-Proxy für die App tut. Sonst
  leitet die App jede Anfrage auf HTTPS um, und der Sidecar folgt keinen
  Weiterleitungen.
- Host- und Origin-Allowlisten wie oben. Keine Datenbankzugangsdaten.

Der Host fordert Betreiber-Capabilities an, beispielsweise `billing.read`.
Die Administration wählt auf der Zustimmungsseite eine ihrer bestätigten LEG
und die bewilligten Rechte. Optional wählt `community:<community_id>` eine LEG
vor. Der ausgestellte Scope enthält genau diese LEG und die bestätigten Rechte.
Der Host schickt diesen Scope, `client_id`, `redirect_uri`, `response_type=code`,
`state`, `code_challenge`, `code_challenge_method=S256` und `resource` an
`/oauth/authorize`. Die bestätigte LEG-Administration meldet sich zuerst im
Dashboard an, öffnet die Autorisierung erneut und bestätigt die angezeigten
Rechte. Deutsch, Französisch, Englisch und Italienisch verwenden die
Übersetzungskataloge.

Der Host tauscht den Code per Formular-POST an `/oauth/token`:
`grant_type=authorization_code`, `code`, `client_id`, `redirect_uri`,
`code_verifier` und dieselbe `resource`. Er verwendet das erhaltene Token als
Bearer für `/mcp`. Der Zugriff gilt ausschliesslich für diese Ressource und LEG.

Der Sidecar introspektiert bei jeder Anfrage mit MCP-Token über
`POST /oauth/introspect`.
Das gemeinsame Secret authentifiziert den Sidecar. Die Antwort enthält neben
Issuer, Audience, Ablauf, Scope und LEG ein separates Downstream-Credential.
Introspektion vermeidet Signaturschlüssel im Sidecar und prüft Widerruf sofort;
sie benötigt dafür pro Anfrage einen zusätzlichen HTTP-Aufruf. Das
Downstream-Credential wird mit HMAC-SHA-256 aus dem zufälligen MCP-Zugriffstoken
und einem separaten Serverschlüssel abgeleitet. So kann die App das Credential
bei authentifizierter Introspektion erneut ausgeben und nur Hashes speichern.
Das MCP-Token allein reicht nicht zur Berechnung des Betreiber-Credentials.
Nur die Flask-App erhält `OPENLEG_OAUTH_DOWNSTREAM_KEY`: 32 zufällige Bytes als
64 kleingeschriebene Hexzeichen, ohne Standardwert. Der Sidecar erhält diesen
Schlüssel nie. Die App verweigert den Start bei fehlendem, falsch formatiertem,
offensichtlich schwachem Schlüssel (weniger als zwölf verschiedene Hexzeichen)
oder Wiederverwendung des Introspektionsschlüssels. Die Prüfung ersetzt keine
zufällige Erzeugung. Ein Schlüsselwechsel sperrt die Introspektion bestehender
Grants; bereits ausgegebene Betreiber-Credentials gelten bis Ablauf oder Widerruf.
Der Betreiber-Client trägt `actor_kind=agent`
und exakt die bewilligten Capabilities. Das Credential gilt höchstens so lange
wie der Grant. Codeaustausch, Introspektion und Betreiberzugriff prüfen, dass
die zustimmende Person weiterhin bestätigte Administration dieser LEG ist.
Abgelaufene oder widerrufene Grants sind auch mit einem bereits erhaltenen
Downstream-Credential unbrauchbar. Fehlender Community-Status sperrt den Grant.

Metadaten: App `/.well-known/oauth-authorization-server`
([RFC 8414](https://www.rfc-editor.org/rfc/rfc8414.html)); Sidecar
`/.well-known/oauth-protected-resource` und
`/.well-known/oauth-protected-resource/mcp`
([RFC 9728](https://www.rfc-editor.org/rfc/rfc9728.html)).
401-Antworten nennen im `scope` des `WWW-Authenticate`-Headers die
Capabilities, die die Anfrage braucht: beim Tool-Aufruf die des Tools, bei der
Zusammenfassung `billing.read`, `cases.read` und `formation.read`, bei einem
ungültigen Token oder unbekannten Tool alle. Die Ressourcenmetadaten nennen
alle in `scopes_supported`.
Die Ressourcenbindung folgt
[RFC 8707](https://www.rfc-editor.org/rfc/rfc8707.html).

Nur lokal kann `OPENLEG_MCP_DEV_STATIC=true` den bisherigen `olk_`-Pfad
aktivieren. Der Prozesseinstieg bindet dann nur an Loopback (`127.0.0.1`,
`::1` oder `localhost`) und startet mit einer anderen Adresse nicht;
auch der Betreiber-Origin muss Loopback sein. Diesen Modus niemals über einen
Produktionsproxy veröffentlichen. In Produktion bleibt die Variable ungesetzt.
Proxy-Logs dürfen keine Authorization-Header, Formularinhalte oder OAuth-
Callback-Querystrings aufzeichnen.

Die Implementierung nutzt Zufallswerte, SHA-256, HMAC und URL-Verarbeitung aus
der Python-Standardbibliothek; sie implementiert kein eigenes JWT-Format.
Der Codeaustausch liefert auch ein opakes Refresh-Token (`olr_`).
Der Host erneuert per Formular-POST an `/oauth/token` mit
`grant_type=refresh_token`, `refresh_token`, `client_id` und derselben
`resource`. Jede erfolgreiche Erneuerung ersetzt Zugriffs- und Refresh-Token
atomar. Dabei ersetzt OpenLEG das Geheimnis desselben Downstream-Credentials.
Das vorherige Zugriffstoken und sein Downstream-Credential werden sofort ungültig.
Refresh funktioniert auch nach Ablauf des Zugriffstokens (300 Sekunden).
Es prüft die absolute Laufzeit der Refresh-Familie, Widerruf und
Wiederverwendung sowie die aktuelle bestätigte Administrationsrolle der
zustimmenden Person in der bewilligten LEG. Introspektion und Operator-Zugriff
prüfen zusätzlich die Laufzeit des aktuellen Zugriffstokens. Nach Ablauf der
Refresh-Familie erfordert weiterer Zugriff neue Zustimmung.
Der Scope bleibt unverändert. Ein optionaler `scope` muss dieselbe Menge von
Berechtigungen enthalten; auch engere Scopes werden abgewiesen.
Refresh-Tokens gelten ab Codeaustausch absolut 30 Tage. Rotation verlängert
diese Frist nicht. Danach ist eine neue Zustimmung nötig.
Eine lebende Refresh-Familie belegt genau einen der zehn Credential-Plätze ihrer
LEG, auch nach Ablauf des Zugriffstokens. Widerruf oder Ablauf der Familie gibt
den Platz frei; eine Erneuerung legt keine zusätzliche Credential-Zeile an.

Die Rotation für öffentliche Clients folgt
[RFC 9700, Abschnitt 4.14](https://www.rfc-editor.org/rfc/rfc9700.html#section-4.14).
OpenLEG speichert nur SHA-256-Hashes und behält verbrauchte Hashes zur
Wiederverwendungserkennung. Ein erneut verwendetes Refresh-Token widerruft
die ganze Freigabe samt Downstream-Credential. Bei zwei gleichzeitigen
Refreshes kann höchstens einer erfolgreich sein; der zweite widerruft auch
die gerade ausgegebenen Tokens. Hosts müssen Refreshes deshalb serialisieren.
Ein verlorenes Refresh-Ergebnis erfordert neue Zustimmung statt Wiederholung.

Die bestätigte LEG-Administration sieht und widerruft Freigaben unter
`/leg/community/{community_id}/operator-api/credentials`. Die HTML-Ansicht
zeigt Client, LEG, Scope, Erstellungszeit und letzte erfolgreiche Introspektion
oder Erneuerung. Widerruf benötigt Sitzung und CSRF-Token; Introspektion und
Refresh prüfen ihn bei jeder Anfrage. OAuth bleibt bis zur vollständigen Bereitschaftsprüfung aus
#838 für Produktion deaktiviert.

Das Zustimmungsformular übernimmt nur die expliziten OAuth-Protokollfelder
aus der Autorisierungsanfrage. Query-Parameter steuern keine Checkboxen oder
LEG-Auswahl. Der POST akzeptiert nur Protokollfelder und Formular-Steuerelemente.
Die bewilligten Capabilities müssen im angefragten Scope liegen; nur eine
aktuell bestätigte Administration kann sie für ihre LEG delegieren.
Angefragte Leserechte (`*.read`) sind vorausgewählt, Schreibrechte
(`*.mutate`) nicht. Wer eine gemischte Anfrage unverändert bestätigt, gibt dem
Host also nur die Leserechte. Bei einer Anfrage nur mit Schreibrechten muss die
Administration mindestens ein Recht auswählen; eine leere Auswahl ergibt
`invalid_scope`. `formation.mutate` und `membership.mutate` schalten auch die
Vorschau der jeweiligen Einreichung an den VNB frei. Einreichungen an den VNB
brauchen weiterhin eine Bestätigung im Dashboard.

Bestehende Freigaben ohne gespeicherten Downstream-Hash können nicht erneuert
werden und benötigen neue Zustimmung. Die Migration übernimmt keine aktuellen
Credential-Hashes, da diese bereits ausserhalb von OAuth rotiert worden sein können.

## Connect an MCP host

Use OAuth for remote access. Register the host's public client ID and exact
callback URL in the Flask app's `OPENLEG_OAUTH_CLIENTS` JSON configuration, for
example `{"host":{"name":"My MCP host","redirect_uris":["https://host.example/callback"]}}`.
There is no dynamic client registration or client secret for these public
clients.

Local hosts such as Claude Code redirect to a port on their own machine. One
public client covers them. Register its callbacks without a port:

```json
{"local":{"name":"Local MCP host","redirect_uris":["http://localhost/callback","http://127.0.0.1/callback","http://[::1]/callback"]}}
```

An `http` URI on `localhost`, `127.0.0.1` or `[::1]` that is registered
without a port matches the same URI on any port from 1 to 65535. RFC 8252
section 7.3 asks this for the IP literals. Section 8.3 discourages
`localhost`; OpenLEG accepts it because Claude Code uses it. The port must be plain digits without a leading zero. Path and
query still match exactly, and the code stays bound to the URI with the port
the host used. A URI registered with a port, and every `https` URI, still
matches exactly. PKCE S256 is required as for every client. In Claude Code:

```sh
claude mcp add --transport http --client-id local openleg https://mcp.example/mcp
claude mcp login openleg
```

Claude Code redirects to `http://localhost:<port>/callback`; `--callback-port`
pins the port when a firewall needs it. Every redirect from the authorization endpoint carries the issuer as `iss`
(RFC 9207), for a code and for an error, and the issuer metadata reports
`authorization_response_iss_parameter_supported`. Hosts that require issuer
identification, such as ChatGPT, then use their stable callback URL.
Configure `OPENLEG_OAUTH_ISSUER=https://app.example` on both services,
`OPENLEG_OAUTH_RESOURCE=https://mcp.example/mcp` on Flask and
`OPENLEG_MCP_RESOURCE=https://mcp.example/mcp` on the sidecar. Configure the
independent downstream key on Flask and the shared introspection secret as
specified above. Keep dev-static mode unset for remote access.

In the host, connect to the resource URL `https://mcp.example/mcp` using that
client ID and registered callback. Resource discovery is at
`https://mcp.example/.well-known/oauth-protected-resource/mcp`; issuer discovery
is at `https://app.example/.well-known/oauth-authorization-server`.
The host sends an authorization-code request with PKCE S256, `state`, the
resource URL and requested scopes to the discovered authorization endpoint.
Sign in to the dashboard as a confirmed community administrator, reopen the
authorization request if needed, choose one community and approve the requested
capabilities on the consent screen. The host exchanges the single-use code
with its PKCE verifier at the token endpoint and sends the access token as a
Bearer on MCP requests. Tokens last 300 seconds. The host must serialize refresh
requests, replace both tokens after each refresh, and request consent again
if refresh fails. Refresh-token reuse revokes the whole grant.

Revoke access in the dashboard at
`/leg/community/{community_id}/operator-api/credentials`. Session and CSRF
protection apply. Revocation rejects the next MCP request and refresh.
For local testing only, dev-static mode accepts existing `olk_` tokens with
both listener and upstream restricted to loopback; see the local command above.

### Available scopes

These capabilities come from the operator contract. The readiness test checks
this table against every `x-openleg-capability` in that contract.

<!-- mcp-scopes:start -->
| Scope | Permission |
| --- | --- |
| `billing.read` | Read billing periods and invoice summaries |
| `cases.read` | Read invoice-case summaries |
| `cases.mutate` | Preview or respond to an invoice case |
| `formation.read` | Read formation submission summaries |
| `formation.mutate` | Preview or request a formation submission |
| `membership.read` | Read membership mutation summaries |
| `membership.mutate` | Preview or request a membership mutation |
| `metering.read` | Read metering jobs and calculated deliveries |
| `metering.mutate` | Request a metering sync through the operator API |
| `payments.read` | Read payment match summaries |
| `payments.mutate` | Preview or confirm an exact payment match |
<!-- mcp-scopes:end -->

The grant also includes exactly one `community:<community_id>` binding. A token
cannot access another community or capabilities the operator did not grant.
A capability does not create an MCP tool: only the tools listed by this sidecar
are callable. For example, `metering.mutate` exists in the operator contract but
does not expose a metering-sync MCP tool.

### Agent limits

Agent requests for formation submissions and membership mutations return
`awaiting_confirmation`. No VNB case, package or delivery exists before a human
administrator confirms in the dashboard. Confirmation checks current authority
and payload again; stale requests expire after 72 hours, and an administrator
can reject a request instead. A membership replay then returns `expired` or
`rejected`, and the change has to be sent again under a new `mutation_id`. A
formation replay is previewed first, so it returns that state only while the
preview still succeeds. A preview makes no
business writes. Invoice-case responses and exact payment confirmations use
their listed tools and capability checks.

Agents cannot manage credentials, approve invoices, change tariffs, edit
invoices, export private data, or write outside the listed tools. They receive
only the operator API's allowlisted projections, without participant identifiers,
bank details, invoice snapshots or raw readings. Public tools are anonymous,
read-only and rate limited by both sidecar and upstream budgets described above.

### Production readiness checklist

- Run `scripts/contribute setup` and configure `DATABASE_URL` for a disposable
  PostgreSQL test environment. Fixtures create and drop their own databases.
- Activate the virtual environment with `source .venv/bin/activate`, then run
  `scripts/mcp_readiness.sh` from this repository. It runs exactly the pinned
  security tests plus `tests/test_mcp_readiness.py`, with randomization disabled.
  Missing or renamed tests, deselection, skip/skipif/xfail markers, runtime skips,
  xfails and any failures reject readiness. Do not filter or shard this command.
- Review the host registration, issuer/resource binding, consent and revocation
  flow, scopes and agent limits above.
- Leave MCP disabled by default. Production enablement happens in the private
  ops repository through the deploy process after this gate passes. This local
  Compose overlay does not enable production.
- Deploy the sidecar from the image that a version tag publishes:
  `ghcr.io/open-leg-ch/openleg-mcp`, built from `Dockerfile.mcp`. The `image.yml`
  workflow scans it, attests its provenance and SBOM, and records its digest like
  the main image. The image runs without root, contains no Flask code and
  refuses to start unless `OPENLEG_MCP_ENABLED=true`.
