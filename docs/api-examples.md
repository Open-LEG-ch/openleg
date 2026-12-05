# API Examples

The public API is available without an API key. Examples use
`https://openleg.ch`; replace the host when testing locally.

## List Municipalities

```bash
curl "https://openleg.ch/api/v1/municipalities?kanton=ZH&limit=5"
```

Use this to discover BFS numbers and public municipality profile fields.

## Municipality Detail

```bash
curl "https://openleg.ch/api/v1/municipalities/261"
```

Returns one municipality profile where public data is available. The optional
`leg_value_gap_stale` field is new in v1. When it is `true`, the latest refresh
could not update the estimate and `leg_value_gap_chf` holds the last available
amount. A null or missing flag means freshness is unknown.

## Tariffs

```bash
curl "https://openleg.ch/api/v1/tariffs/261?year=2026"
```

Returns public ElCom tariff rows for the municipality and year.

## LEG Potential

```bash
curl "https://openleg.ch/api/v1/municipalities/261/leg-potential?year=2026&grid_reduction_pct=40&participants=10"
```

Returns a LEG savings estimate for planning. This route and `POST /api/v1/leg/value-gap`
return HTTP 404 with `No usable H4 tariff found` when the requested year has no
H4 tariff with a positive, finite grid fee and total tariff.

## Search

```bash
curl "https://openleg.ch/api/v1/search?q=Zürich&limit=5"
```

Use search before linking users to a municipality route.

## Documentation

```bash
curl "https://openleg.ch/api/v1/docs"
```

For browser usage, open `/api/v1/docs`.
# Private Betreiberintegrationen

Die versionierte, community-begrenzte API und signierte Events sind in der
Betreiber-API-Dokumentation beschrieben.
