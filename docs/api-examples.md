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
curl "https://openleg.ch/api/v1/municipalities/261/tariffs?year=2026"
```

The response includes the municipality's `bfs_number`, a list of ElCom
`tariffs`, and their `count`. Each row includes the operator, municipality,
year, consumer category, and total, energy, grid, municipal fee, and KEV
amounts in Rp./kWh.

`year=2026` returns only rows for 2026. Omit `year` to get all available
years, newest first. If no rows match, the API returns HTTP 200 with an empty
`tariffs` list and a `count` of 0.

## LEG Potential

```bash
curl "https://openleg.ch/api/v1/municipalities/261/leg-potential?year=2026&grid_reduction_pct=40&participants=10"
```

Returns a LEG savings estimate for planning. This route and `POST /api/v1/leg/value-gap`
return HTTP 404 with `No usable H4 tariff found` when the requested year has no
H4 tariff with a positive, finite grid fee and total tariff.

## LEG Value Gap

```bash
curl https://openleg.ch/api/v1/leg/value-gap \
  -H 'Content-Type: application/json' \
  -d '{"bfs_number":261,"year":2026,"num_participants":20,"avg_consumption_kwh":5000}'
```

`grid_fee_reduction` is the grid fee discount in Rp./kWh for the requested
tariff year. Multiply it by `avg_consumption_kwh` (annual kWh per household)
and divide by 100 to get `annual_savings_per_household` in CHF per year.
`total_community_savings` is the annual CHF amount for all participating
households counted by `num_participants`. Both amounts are rounded separately
to cents.

The assumptions report the H4 grid fee in Rp./kWh, the discount as a
percentage, and the typical H4 household consumption in kWh per year.

## LEG Financial Model

```bash
curl https://openleg.ch/api/v1/leg/financial-model \
  -H 'Content-Type: application/json' \
  -d '{"bfs_number":261,"scenario":{"community_size":10,"pv_kwp":30,"consumption_kwh":4500}}'
```

Each projection has a `year` from 1 to 10. `annual_savings_chf` covers that
year and `cumulative_savings_chf` covers year 1 through that year.
`grid_fee_savings_total_10y` is the total projected household savings in CHF
over all ten years, equal to the final year's `cumulative_savings_chf`.

`roi_years` is CHF 199 divided by the first year's household savings, rounded
to one decimal. It is `null` when those savings are zero or negative. CHF 199 is
a fixed amount in the calculation. OpenLEG does not charge it, and it does not
include the cost of the solar installation.

`co2_reduction_kg_year` estimates kilograms of CO2 avoided per year. The
assumptions give electricity prices in Rp./kWh, community size in households,
annual solar yield in kWh per kWp, and the self-consumption share as a
percentage.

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
