# SPDX-License-Identifier: AGPL-3.0-or-later
"""
Public data fetchers for OpenLEG.
Aggregates Swiss government open data: ElCom tariffs, Energie Reporter, Sonnendach.
Fetch and parse upstream data, then check plausibility before publication.
"""

import csv
import io
import logging
import zipfile
from datetime import UTC, datetime
from math import isfinite

import requests

import public_data_quality as quality

logger = logging.getLogger(__name__)
_BFS_COLUMNS = ("BFS_NR", "bfs_nr", "gemeinde_bfs")
_ENERGIE_REPORTER_REQUIRED_COLUMNS = (
    _BFS_COLUMNS,
    ("GEMEINDENAME", "gemeindename", "name", "municipality"),
    ("KANTON", "kanton", "canton"),
    ("anteil_dachflaechen_solar", "solar_potential_pct", "solar_potential_usage"),
    ("anteil_ev", "ev_share_pct", "electric_car_share"),
    ("anteil_erneuerbar_heizen", "renewable_heating_pct", "renewable_heating_share"),
    (
        "stromverbrauch_mwh",
        "electricity_consumption_mwh",
        "elec_consumption_mwh_per_year",
    ),
    (
        "erneuerbare_produktion_mwh",
        "renewable_production_mwh",
        "renelec_production_mwh_per_year",
    ),
)
_SONNENDACH_REQUIRED_COLUMNS = (
    _BFS_COLUMNS,
    ("dachflaeche_total_m2", "total_roof_area_m2"),
    ("dachflaeche_geeignet_m2", "suitable_roof_area_m2"),
    ("potenzial_kwh_jahr", "potential_kwh_year"),
    ("potenzial_kwp", "potential_kwp"),
    ("auslastung_pct", "utilization_pct"),
)


def _has_required_columns(reader, required_columns) -> bool:
    fieldnames = set(reader.fieldnames or ())
    return all(fieldnames.intersection(aliases) for aliases in required_columns)


# === SPARQL / ElCom ===

LINDAS_ENDPOINT = "https://lindas.admin.ch/query"

ELCOM_SPARQL_TEMPLATE = """
PREFIX schema: <http://schema.org/>
PREFIX cube: <https://cube.link/>
PREFIX elcom: <https://energy.ld.admin.ch/elcom/electricityprice/dimension/>

SELECT ?operator ?category ?total ?energy ?grid ?municipality_fee ?kev
WHERE {{
  ?obs a cube:Observation ;
       elcom:municipality <https://ld.admin.ch/municipality/{bfs}> ;
       elcom:period "{year}"^^<http://www.w3.org/2001/XMLSchema#gYear> ;
       elcom:operator ?operatorUri ;
       elcom:category ?categoryUri ;
       elcom:total ?total .

  OPTIONAL {{ ?obs elcom:gridusage ?grid }}
  OPTIONAL {{ ?obs elcom:energy ?energy }}
  OPTIONAL {{ ?obs elcom:charge ?municipality_fee }}
  OPTIONAL {{ ?obs elcom:aidfee ?kev }}

  ?operatorUri schema:name ?operator .
  ?categoryUri schema:name ?category .
}}
ORDER BY ?operator ?category
"""


def fetch_elcom_tariffs(bfs_number: int, year: int = 2026) -> list[dict] | None:
    """Query LINDAS SPARQL endpoint for ElCom tariffs of a municipality.

    Returns None when the upstream cannot be fetched, [] when it has no rows.
    """
    sparql = ELCOM_SPARQL_TEMPLATE.format(bfs=bfs_number, year=year)
    try:
        resp = requests.post(
            LINDAS_ENDPOINT,
            data={"query": sparql},
            headers={"Accept": "application/sparql-results+json"},
            timeout=30,
        )
        resp.raise_for_status()
        data = resp.json()
        results = []
        for binding in data.get("results", {}).get("bindings", []):
            results.append(
                {
                    "bfs_number": bfs_number,
                    "year": year,
                    "operator_name": binding.get("operator", {}).get("value", ""),
                    "category": binding.get("category", {}).get("value", ""),
                    "total_rp_kwh": _parse_decimal(binding.get("total")),
                    "energy_rp_kwh": _parse_decimal(binding.get("energy")),
                    "grid_rp_kwh": _parse_decimal(binding.get("grid")),
                    "municipality_fee_rp_kwh": _parse_decimal(
                        binding.get("municipality_fee")
                    ),
                    "kev_rp_kwh": _parse_decimal(binding.get("kev")),
                }
            )
        logger.info(
            f"[PUBLIC_DATA] ElCom: {len(results)} tariff records for BFS {bfs_number}/{year}"
        )
        return results
    except Exception:
        logger.error("[PUBLIC_DATA] ElCom fetch failed for BFS %s", bfs_number)
        return None


def _parse_decimal(binding_value):
    """Parse SPARQL decimal binding to float."""
    if not binding_value:
        return None
    try:
        return float(binding_value.get("value"))
    except (ValueError, TypeError):
        return None


# === Energie Reporter ===

ENERGIE_REPORTER_URL = (
    "https://ckan.opendata.swiss/api/3/action/package_show?id=energie-reporter"
)
ENERGIE_REPORTER_ARCHIVE_URL = (
    "https://opendata.geoimpact.ch/energiereporter/energyreporter_latest.zip"
)


def _reporter_archive_csv(url):
    compressed = bytearray()
    with requests.get(url, timeout=30, stream=True) as response:
        response.raise_for_status()
        for chunk in response.iter_content(64 * 1024):
            compressed.extend(chunk)
            if len(compressed) > 5 * 1024 * 1024:
                raise ValueError("Energie Reporter archive is too large")
    with zipfile.ZipFile(io.BytesIO(compressed)) as archive:
        members = archive.infolist()
        if (
            len(members) > 100
            or sum(item.file_size for item in members) > 20 * 1024 * 1024
        ):
            raise ValueError("Energie Reporter archive contents are too large")
        municipal = [
            item
            for item in members
            if item.filename.rsplit("/", 1)[-1]
            == "energyreporter_municipality_latest.csv"
        ]
        if len(municipal) != 1 or municipal[0].file_size > 10 * 1024 * 1024:
            raise ValueError(
                "Energie Reporter municipality CSV is missing or ambiguous"
            )
        return archive.read(municipal[0]).decode("utf-8-sig")


def _reporter_percentage(row, legacy, canonical, fraction):
    percentage = _safe_float(row.get(legacy) or row.get(canonical))
    if percentage is not None:
        return percentage
    ratio = _safe_float(row.get(fraction))
    return ratio * 100 if ratio is not None else None


def fetch_energie_reporter() -> list[dict] | None:
    """Download Energie Reporter data from opendata.swiss and parse into per-municipality dicts."""
    try:
        try:
            resp = requests.get(ENERGIE_REPORTER_URL, timeout=15)
            resp.raise_for_status()
            pkg = resp.json().get("result", {})
        except requests.RequestException:
            # The publisher documents this stable latest archive independently
            # of CKAN. Metadata outages must not hide an available delivery.
            pkg = {
                "resources": [{"format": "ZIP", "url": ENERGIE_REPORTER_ARCHIVE_URL}]
            }
        csv_url = None
        for resource in pkg.get("resources", []):
            if resource.get("format", "").upper() == "CSV":
                csv_url = resource.get("url")
                break

        if csv_url:
            csv_resp = requests.get(csv_url, timeout=30)
            csv_resp.raise_for_status()
            csv_resp.encoding = csv_resp.apparent_encoding or "utf-8"
            contents, delimiter = csv_resp.text, ";"
        else:
            archive_url = next(
                (
                    resource.get("url", "")
                    for resource in pkg.get("resources", [])
                    if resource.get("format", "").upper() == "ZIP"
                    and resource.get("url", "").endswith("/energyreporter_latest.zip")
                ),
                None,
            )
            if not archive_url:
                logger.warning(
                    "[PUBLIC_DATA] Energie Reporter: no supported resource found"
                )
                return None
            contents, delimiter = _reporter_archive_csv(archive_url), ","

        reader = csv.DictReader(io.StringIO(contents), delimiter=delimiter)
        if not _has_required_columns(reader, _ENERGIE_REPORTER_REQUIRED_COLUMNS):
            logger.error("[PUBLIC_DATA] Energie Reporter CSV schema is incompatible")
            return None
        results = []
        for row in reader:
            bfs = _safe_int(
                row.get("BFS_NR") or row.get("bfs_nr") or row.get("gemeinde_bfs")
            )
            if not bfs:
                continue
            results.append(
                {
                    "bfs_number": bfs,
                    "name": row.get("GEMEINDENAME")
                    or row.get("gemeindename")
                    or row.get("name")
                    or row.get("municipality", ""),
                    "kanton": row.get("KANTON")
                    or row.get("kanton")
                    or row.get("canton", ""),
                    "solar_potential_pct": _reporter_percentage(
                        row,
                        "anteil_dachflaechen_solar",
                        "solar_potential_pct",
                        "solar_potential_usage",
                    ),
                    "solar_installed_kwp": _safe_float(
                        row.get("solar_power_installed_kwp")
                    ),
                    "ev_share_pct": _reporter_percentage(
                        row, "anteil_ev", "ev_share_pct", "electric_car_share"
                    ),
                    "renewable_heating_pct": _reporter_percentage(
                        row,
                        "anteil_erneuerbar_heizen",
                        "renewable_heating_pct",
                        "renewable_heating_share",
                    ),
                    "electricity_consumption_mwh": _safe_float(
                        row.get("stromverbrauch_mwh")
                        or row.get("electricity_consumption_mwh")
                        or row.get("elec_consumption_mwh_per_year")
                    ),
                    "renewable_production_mwh": _safe_float(
                        row.get("erneuerbare_produktion_mwh")
                        or row.get("renewable_production_mwh")
                        or row.get("renelec_production_mwh_per_year")
                    ),
                }
            )
        logger.info(
            f"[PUBLIC_DATA] Energie Reporter: {len(results)} municipalities parsed"
        )
        return results
    except Exception:
        logger.error("[PUBLIC_DATA] Energie Reporter fetch failed")
        return None


# === Sonnendach ===

SONNENDACH_URL = (
    "https://ckan.opendata.swiss/api/3/action/package_show"
    "?id=solarenergiepotenziale-der-schweizer-gemeinden"
)
SONNENDACH_CSV_URL = (
    "https://www.uvek-gis.admin.ch/BFE/ogd/52/"
    "Solarenergiepotenziale_Gemeinden_Daecher_und_Fassaden.csv"
)


def fetch_sonnendach_municipal() -> list[dict] | None:
    """Download municipal-level solar potential from opendata.swiss."""
    try:
        try:
            resp = requests.get(SONNENDACH_URL, timeout=15)
            resp.raise_for_status()
            pkg = resp.json().get("result", {})
        except requests.RequestException:
            pkg = {"resources": [{"format": "CSV", "url": SONNENDACH_CSV_URL}]}
        csv_url = None
        for resource in pkg.get("resources", []):
            fmt = resource.get("format", "").upper()
            name = resource.get("name") or ""
            if isinstance(name, dict):
                name = " ".join(name.values())
            name = name.lower()
            if fmt == "CSV" and (
                "gemeinde" in name or "municipal" in name or "kommun" in name
            ):
                csv_url = resource.get("url")
                break
        # Fallback: any CSV
        if not csv_url:
            for resource in pkg.get("resources", []):
                if resource.get("format", "").upper() == "CSV":
                    csv_url = resource.get("url")
                    break

        if not csv_url:
            logger.warning("[PUBLIC_DATA] Sonnendach: no CSV resource found")
            return None

        csv_resp = requests.get(csv_url, timeout=30)
        csv_resp.raise_for_status()
        csv_resp.encoding = csv_resp.apparent_encoding or "utf-8"

        contents = csv_resp.text.lstrip("\ufeff")
        bfe_schema = contents.startswith("MunicipalityNumber,")
        reader = csv.DictReader(
            io.StringIO(contents), delimiter="," if bfe_schema else ";"
        )
        required_columns = (
            (
                ("MunicipalityNumber",),
                ("Scenario1_RoofsOnly_PotentialSolarElectricity_GWh",),
            )
            if bfe_schema
            else _SONNENDACH_REQUIRED_COLUMNS
        )
        if not _has_required_columns(reader, required_columns):
            logger.error("[PUBLIC_DATA] Sonnendach CSV schema is incompatible")
            return None
        results = []
        for row in reader:
            bfs = _safe_int(
                row.get("BFS_NR")
                or row.get("bfs_nr")
                or row.get("gemeinde_bfs")
                or row.get("MunicipalityNumber")
            )
            if not bfs:
                continue
            potential_gwh = _safe_float(
                row.get("Scenario1_RoofsOnly_PotentialSolarElectricity_GWh")
            )
            results.append(
                {
                    "bfs_number": bfs,
                    "total_roof_area_m2": _safe_float(
                        row.get("dachflaeche_total_m2") or row.get("total_roof_area_m2")
                    ),
                    "suitable_roof_area_m2": _safe_float(
                        row.get("dachflaeche_geeignet_m2")
                        or row.get("suitable_roof_area_m2")
                    ),
                    "potential_kwh_year": potential_gwh * 1_000_000
                    if potential_gwh is not None
                    else _safe_float(
                        row.get("potenzial_kwh_jahr") or row.get("potential_kwh_year")
                    ),
                    "potential_kwp": _safe_float(
                        row.get("potenzial_kwp") or row.get("potential_kwp")
                    ),
                    "utilization_pct": _safe_float(
                        row.get("auslastung_pct") or row.get("utilization_pct")
                    ),
                }
            )
        logger.info(f"[PUBLIC_DATA] Sonnendach: {len(results)} municipalities parsed")
        return results
    except Exception:
        logger.error("[PUBLIC_DATA] Sonnendach fetch failed")
        return None


# === Computed Metrics ===


def compute_leg_value_gap(h4_tariff: dict, grid_reduction_pct: float = 40.0) -> dict:
    """
    Calculate LEG value gap from grid fee component.
    grid_reduction_pct: typical LEG grid fee reduction (40% for NE7).
    """
    grid_rp = float(h4_tariff.get("grid_rp_kwh", 0) or 0)
    total_rp = float(h4_tariff.get("total_rp_kwh", 0) or 0)
    if not (isfinite(grid_rp) and isfinite(total_rp) and grid_rp > 0 and total_rp > 0):
        return {"annual_savings_chf": 0, "monthly_savings_chf": 0, "savings_pct": 0}

    savings_rp_kwh = grid_rp * (grid_reduction_pct / 100.0)
    # Assume H4: 4500 kWh/year typical household
    annual_kwh = 4500
    annual_savings_chf = savings_rp_kwh * annual_kwh / 100.0  # Rp to CHF

    return {
        "grid_fee_rp_kwh": round(grid_rp, 2),
        "savings_rp_kwh": round(savings_rp_kwh, 2),
        "annual_savings_chf": round(annual_savings_chf, 2),
        "monthly_savings_chf": round(annual_savings_chf / 12, 2),
        "savings_pct": round(savings_rp_kwh / total_rp * 100, 1) if total_rp > 0 else 0,
        "grid_reduction_pct": grid_reduction_pct,
        "assumed_consumption_kwh": annual_kwh,
    }


def select_h4_tariff(tariffs, *, grid_reduction_pct: float = 40.0):
    """Return the first usable H4 in the order supplied by the caller."""
    h4_tariffs = [t for t in tariffs if str(t.get("category")).startswith("H4")]
    for tariff in h4_tariffs:
        gap = compute_leg_value_gap(tariff, grid_reduction_pct=grid_reduction_pct)
        if "grid_fee_rp_kwh" in gap:
            return tariff, gap
    # A partial tariff can still supply measured fields to the profile pages.
    return (h4_tariffs[0] if h4_tariffs else None), None


def compute_energy_transition_score(profile: dict) -> float:
    """
    Weighted 0-100 score for energy transition progress.
    Solar 30%, EVs 20%, Heating 25%, Production 25%.
    """
    solar = min(float(profile.get("solar_potential_pct", 0) or 0), 100) / 100.0
    ev = min(float(profile.get("ev_share_pct", 0) or 0), 30) / 30.0  # 30% = max score
    heating = min(float(profile.get("renewable_heating_pct", 0) or 0), 100) / 100.0

    consumption = float(profile.get("electricity_consumption_mwh", 0) or 0)
    production = float(profile.get("renewable_production_mwh", 0) or 0)
    prod_ratio = min(production / consumption, 1.0) if consumption > 0 else 0

    score = (solar * 30) + (ev * 20) + (heating * 25) + (prod_ratio * 25)
    return round(score, 1)


# === Orchestration ===

_UNSET = object()


def _select_bulk_row(
    data: list[dict] | None, bfs_number: int
) -> tuple[dict | None, str]:
    """Locate a municipality row in a bulk result and classify the outcome."""
    if data is None:
        return None, "fetch_failed"
    if not data:
        return None, "empty"
    row = next(
        (entry for entry in reversed(data) if entry.get("bfs_number") == bfs_number),
        None,
    )
    return row, "ok" if row else "missing_row"


def _bulk_rows(data, kanton=None):
    return {
        row["bfs_number"]: row
        for row in data or []
        if row.get("bfs_number")
        and (not kanton or row.get("kanton", "").upper() == kanton)
    }


def _held_reporter_relabel(cur, data, publishing):
    import database as db

    holds = db.find_reporter_relabel_holds(cur, list(publishing)) if publishing else []
    if not holds:
        return None
    incoming = {
        (str(row["bfs_number"]), row.get("kanton", "").upper()): row
        for row in data
        if row.get("bfs_number")
    }
    for hold in holds:
        members = hold["reporter_relabel_members"]
        # Rebuild the original scope using the held rows' labels and membership.
        if not incoming.keys() >= members.items():
            continue
        projection = [incoming[member] for member in members.items()]
        if not any(publishing.get(row["bfs_number"]) == row for row in projection):
            continue
        if held := quality.held_rows(
            cur, "energie_reporter", hold["scope"], projection
        ):
            return held
    return None


def _check_reporter_delivery(cur, data, kanton=None, *, bfs_number=None):
    import database as db

    source = "energie_reporter"
    national_by_bfs = _bulk_rows(data)
    national = list(national_by_bfs.values())
    published = db.published_reporter_cantons(cur, list(national_by_bfs))
    if bfs_number is not None:
        kanton = (
            published.get(bfs_number)
            or national_by_bfs[bfs_number].get("kanton", "").upper()
        )
    rows = _bulk_rows(data, kanton) if kanton else national_by_bfs
    publishing = (
        {bfs_number: national_by_bfs[bfs_number]}
        if bfs_number is not None
        else rows.copy()
    )
    if bfs_number is not None:
        # Check the last row that standalone refresh will actually write.
        rows[bfs_number] = national_by_bfs[bfs_number]
    if held := quality.held_reporter_municipalities(cur, publishing.values()):
        return held
    if held := _held_reporter_relabel(cur, data, publishing):
        return held
    if kanton:
        if held := quality.held_rows(cur, source, "CH", national):
            return held
        # Include known members even if the delivery relabelled them.
        for bfs, row in national_by_bfs.items():
            if published.get(bfs) == kanton:
                rows.setdefault(bfs, row)
    else:
        # A national publication must respect holds on its canton subsets.
        for scope in sorted({row.get("kanton", "").upper() for row in national} - {""}):
            if held := quality.held_rows(
                cur, source, scope, list(_bulk_rows(data, scope).values())
            ):
                return held

    identity_conflict = any(
        bfs in published and "kanton" in row and row["kanton"].upper() != published[bfs]
        for bfs, row in rows.items()
    )
    return quality.check(
        cur,
        source,
        kanton or "CH",
        list(rows.values()),
        identity_conflict=identity_conflict,
    )


def invalidate_profile_cache(bfs_number: int) -> None:
    """Invalidate after a write. The cache TTL bounds staleness on failure."""
    try:
        import municipality_profile

        municipality_profile.invalidate_profile_cache(bfs_number)
    except Exception as e:
        logger.warning(
            f"[PUBLIC] Profile cache invalidation failed for {bfs_number}: {e}"
        )


def refresh_municipality(
    bfs_number: int,
    year: int = 2026,
    *,
    _energie_reporter=_UNSET,
    _sonnendach=_UNSET,
    _checked_bulk=False,
    _held_sources=(),
) -> dict:
    """Fetch all sources for one municipality, compute derived fields.

    Keyword-only _energie_reporter/_sonnendach accept preloaded bulk results
    from refresh_canton; when left unset each source is fetched here.
    """
    import database as db

    result = {"bfs_number": bfs_number, "sources": {}}

    # Energie Reporter (bulk): locate this municipality's row
    er_data = (
        fetch_energie_reporter() if _energie_reporter is _UNSET else _energie_reporter
    )
    er_row, er_status = _select_bulk_row(er_data, bfs_number)
    result["sources"]["energie_reporter"] = er_status

    # Sonnendach (bulk): locate this municipality's row
    sd_data = fetch_sonnendach_municipal() if _sonnendach is _UNSET else _sonnendach
    sd_row, sd_status = _select_bulk_row(sd_data, bfs_number)
    result["sources"]["sonnendach"] = sd_status

    # ElCom tariffs
    tariffs = fetch_elcom_tariffs(bfs_number, year)
    if not tariffs:
        result["sources"]["elcom"] = "fetch_failed" if tariffs is None else "empty"

    holds = []
    bulk = not _checked_bulk and bool(er_row or sd_row)
    with db.municipality_refresh_transaction(bfs_number, bulk=bulk) as cur:
        if not _checked_bulk:
            if er_row is not None and (
                hold := _check_reporter_delivery(cur, er_data, bfs_number=bfs_number)
            ):
                holds.append(hold)
                result["sources"]["energie_reporter"] = "held"
                er_row = None
            if sd_row is not None and (
                hold := quality.check(
                    cur, "sonnendach", "CH", list(_bulk_rows(sd_data).values())
                )
            ):
                holds.append(hold)
                result["sources"]["sonnendach"] = "held"
                sd_row = None
        for source in _held_sources:
            result["sources"][source] = "held"

        if tariffs is not None and (
            hold := quality.check(cur, "elcom", f"{bfs_number}:{year}", tariffs)
        ):
            holds.append(hold)
            tariffs = None
            result["sources"]["elcom"] = "held"
        if er_data is None and sd_data is None and not tariffs:
            changed = db.mark_leg_value_gap_stale(bfs_number, cur=cur)
            result["persistence"] = "skipped"
        else:
            changed = _persist_municipality_refresh(
                cur,
                result,
                tariffs,
                er_row,
                sd_row,
                persist_sonnendach=not _checked_bulk,
            )

    if changed:
        invalidate_profile_cache(bfs_number)
    if holds:
        result["holds"] = [quality.alert(hold) for hold in holds]
    return result


def backfill_elcom(bfs_number, year, tariffs):
    """Use the tariff gate without creating a profile or a savings estimate."""
    import database as db

    with db.municipality_refresh_transaction(bfs_number) as cur:
        held = quality.check(cur, "elcom", f"{bfs_number}:{year}", tariffs)
        saved = 0 if held else db.save_elcom_tariffs(tariffs, cur=cur)
    if saved:
        invalidate_profile_cache(bfs_number)
    return saved, quality.alert(held)


def _persist_municipality_refresh(
    cur, result, tariffs, er_row, sd_row, *, source_only=False, persist_sonnendach=False
):
    import database as db

    bfs_number = result["bfs_number"]
    # Keep the municipality lock while recovering from a failed write.
    cur.execute("SAVEPOINT municipality_refresh")
    persisted_tariffs = []
    if tariffs:
        try:
            saved, persisted_tariffs = db.save_elcom_tariffs_with_readback(
                tariffs, cur=cur
            )
        except Exception:
            logger.error("[PUBLIC_DATA] Tariff write failed for BFS %s", bfs_number)
            cur.execute("ROLLBACK TO SAVEPOINT municipality_refresh")
            saved = 0
        result["sources"]["elcom"] = {"records": len(tariffs), "saved": saved}

    # The ElCom response is ordered by operator, then category. Keep that
    # order while calculating from the final persisted values.
    _, value_gap = select_h4_tariff(persisted_tariffs)

    # Get existing profile or create stub
    existing = db.get_municipality_profile(bfs_number, cur=cur)
    stored_sources = (existing or {}).get("data_sources")
    data_sources = dict(stored_sources) if isinstance(stored_sources, dict) else {}
    preserve_gap = source_only and tariffs is None
    gap_stale = value_gap is None
    if gap_stale:
        value_gap = {
            "annual_savings_chf": (existing or {}).get("leg_value_gap_chf"),
            "stale": True,
        }
    elif value_gap["annual_savings_chf"] == 0:
        data_sources["leg_value_gap_valid_h4"] = True
    else:
        data_sources.pop("leg_value_gap_valid_h4", None)
    if not preserve_gap:
        data_sources["leg_value_gap_stale"] = gap_stale
        if result["sources"].get("elcom") != "held":
            data_sources["elcom"] = bool(tariffs)
    if result["sources"]["energie_reporter"] not in {"fetch_failed", "held"}:
        data_sources["energie_reporter"] = er_row is not None
    data_sources["last_refresh"] = datetime.now(UTC).isoformat()
    profile = {
        "bfs_number": bfs_number,
        "name": existing.get("name", "") if existing else "",
        "kanton": existing.get("kanton", "ZH") if existing else "ZH",
        "population": existing.get("population") if existing else None,
        "solar_potential_pct": existing.get("solar_potential_pct")
        if existing
        else None,
        "solar_installed_kwp": existing.get("solar_installed_kwp")
        if existing
        else None,
        "ev_share_pct": existing.get("ev_share_pct") if existing else None,
        "renewable_heating_pct": existing.get("renewable_heating_pct")
        if existing
        else None,
        "electricity_consumption_mwh": existing.get("electricity_consumption_mwh")
        if existing
        else None,
        "renewable_production_mwh": existing.get("renewable_production_mwh")
        if existing
        else None,
        "leg_value_gap_chf": (
            (existing or {}).get("leg_value_gap_chf")
            if preserve_gap
            else None
            if gap_stale
            else value_gap["annual_savings_chf"]
        ),
        "data_sources": data_sources,
    }
    if er_row is None:
        profile["energy_transition_score"] = (
            existing.get("energy_transition_score") if existing else None
        )
    else:
        profile.update(
            {
                "name": er_row.get("name", ""),
                "kanton": er_row["kanton"].upper()
                if "kanton" in er_row
                else profile["kanton"],
                "population": er_row.get("population", profile["population"]),
                "solar_potential_pct": er_row.get("solar_potential_pct"),
                "ev_share_pct": er_row.get("ev_share_pct"),
                "renewable_heating_pct": er_row.get("renewable_heating_pct"),
                "electricity_consumption_mwh": er_row.get(
                    "electricity_consumption_mwh"
                ),
                "renewable_production_mwh": er_row.get("renewable_production_mwh"),
            }
        )
        profile["energy_transition_score"] = compute_energy_transition_score(profile)
    if er_row and er_row.get("solar_installed_kwp") is not None:
        profile["solar_installed_kwp"] = er_row["solar_installed_kwp"]
        data_sources["reporter_installed_kwp"] = True
        data_sources.pop("sonnendach_installed_kwp", None)
    elif (
        sd_row
        and sd_row.get("potential_kwp") is not None
        and result["sources"]["energie_reporter"] != "held"
        and not (source_only and data_sources.get("reporter_installed_kwp"))
    ):
        profile["solar_installed_kwp"] = sd_row["potential_kwp"]
        data_sources.pop("reporter_installed_kwp", None)
        data_sources["sonnendach_installed_kwp"] = True
    if result["sources"]["sonnendach"] not in {"fetch_failed", "held"}:
        # Only a stub can establish capacity provenance from the legacy flag.
        data_sources["sonnendach"] = sd_row is not None or (
            profile["solar_installed_kwp"] is not None
            and data_sources.get("sonnendach") is True
            and data_sources.get("reporter_installed_kwp") is not True
            and data_sources.get("energie_reporter") is not True
            and not profile["name"]
            and (profile["kanton"] or "").upper() in {"", "ZH"}
            and profile["population"] is None
            and profile["energy_transition_score"] is None
            and all(
                profile[field] is None
                for field in quality.REPORTER_REQUIRED_MEASUREMENTS
            )
        )
    try:
        if sd_row is not None and persist_sonnendach:
            db.save_sonnendach_municipal(sd_row, cur=cur)
        profile_saved = db.save_municipality_profile(profile, cur=cur)
    except Exception:
        logger.error("[PUBLIC_DATA] Profile write failed for BFS %s", bfs_number)
        profile_saved = False
    if not profile_saved:
        cur.execute("ROLLBACK TO SAVEPOINT municipality_refresh")
        if tariffs:
            result["sources"]["elcom"]["saved"] = 0
        result["persistence"] = "profile_write_failed"
        return db.mark_leg_value_gap_stale(bfs_number, cur=cur)
    result["profile"] = {
        **profile,
        "leg_value_gap_chf": value_gap["annual_savings_chf"],
    }
    result["value_gap"] = value_gap
    return True


def refresh_canton(kanton: str = "ZH", year: int = 2026) -> dict:
    """Batch refresh: fetch Energie Reporter + Sonnendach, then per-municipality ElCom."""
    import database as db

    target_kanton = (kanton or "").strip().upper()
    result = {"kanton": target_kanton or kanton, "municipalities": 0, "errors": []}

    er_data = fetch_energie_reporter()
    sd_data = fetch_sonnendach_municipal()
    er_by_bfs = _bulk_rows(er_data, target_kanton)
    sd_by_bfs = _bulk_rows(sd_data)
    result["energie_reporter_records"] = len(er_by_bfs)
    result["sonnendach_records"] = len(sd_by_bfs)
    holds = []
    held_sources = set()

    with db.public_data_transaction() as cur:
        if not db.lock_public_data_bulk(cur, wait=False):
            result["errors"].append({"error": "refresh_busy"})
            return result
        for source, data in (
            ("energie_reporter", er_data),
            ("sonnendach", sd_data),
        ):
            if data is None:
                result["errors"].append({"source": source, "error": "fetch_failed"})
                continue
            held = (
                _check_reporter_delivery(cur, data, target_kanton)
                if source == "energie_reporter"
                else quality.check(cur, source, "CH", list(sd_by_bfs.values()))
            )
            if held:
                holds.append(held)
                held_sources.add(source)
                result["errors"].append({"source": source, "error": "held"})

        if "sonnendach" not in held_sources:
            for entry in sd_by_bfs.values():
                db.save_sonnendach_municipal(entry)
        all_bfs = set(er_by_bfs) if "energie_reporter" not in held_sources else set()
        all_bfs.update(
            profile["bfs_number"]
            for profile in db.get_all_municipality_profiles(
                kanton=target_kanton or None
            )
        )
        if target_kanton == "ZH":
            all_bfs.update(ZH_BFS_NUMBERS)
        er_preloaded = (
            None
            if er_data is None or "energie_reporter" in held_sources
            else list(er_by_bfs.values())
        )
        sd_preloaded = (
            None
            if sd_data is None or "sonnendach" in held_sources
            else list(sd_by_bfs.values())
        )
        _refresh_canton_profiles(
            result, all_bfs, year, er_preloaded, sd_preloaded, held_sources
        )

    if holds:
        result.setdefault("holds", []).extend(quality.alert(hold) for hold in holds)
    return result


def _refresh_canton_profiles(
    result, all_bfs, year, er_preloaded, sd_preloaded, held_sources
):
    for bfs in sorted(all_bfs):
        try:
            municipal = refresh_municipality(
                bfs,
                year=year,
                _energie_reporter=er_preloaded,
                _sonnendach=sd_preloaded,
                _checked_bulk=True,
                _held_sources=held_sources,
            )
            if municipal.get("holds"):
                result.setdefault("holds", []).extend(municipal["holds"])
            persistence = municipal.get("persistence")
            if persistence == "profile_write_failed":
                result["errors"].append({"bfs": bfs, "error": persistence})
            if persistence not in {"skipped", "profile_write_failed"}:
                result["municipalities"] += 1
        except Exception:
            logger.error("[PUBLIC_DATA] Municipality refresh failed for BFS %s", bfs)
            result["errors"].append({"bfs": bfs, "error": "refresh_failed"})


# === Helpers ===


def _safe_int(val) -> int | None:
    if val is None:
        return None
    try:
        return int(val)
    except (ValueError, TypeError):
        return None


def _safe_float(val) -> float | None:
    if val is None:
        return None
    try:
        return float(str(val).replace(",", "."))
    except (ValueError, TypeError):
        return None


# Key ZH municipalities (BFS numbers)
ZH_BFS_NUMBERS = [
    261,  # Dietikon
    247,  # Schlieren
    242,  # Urdorf
    230,  # Winterthur
    159,  # Wädenswil
    295,  # Horgen
    191,  # Dübendorf
    62,  # Kloten
    66,  # Opfikon
    53,  # Bülach
    198,  # Uster
    296,  # Illnau-Effretikon
    261,  # Zürich (duplicate Dietikon removed, add Zürich)
]
# Remove duplicates
ZH_BFS_NUMBERS = list(set(ZH_BFS_NUMBERS))


def review_held_batch(batch_id, action, reviewer):
    """Apply a pending operator decision with the same locks as automatic refresh."""
    import database as db
    import solar_forecast_cache

    changed = []
    released_fingerprint = None
    with db.public_data_transaction() as cur:
        identity = db.get_public_data_hold(cur, batch_id)
        if identity is None:
            return "missing"
        source, scope = identity["source"], identity["scope"]
        if action == "release":
            if source == "elcom":
                db.lock_municipality_refresh(cur, int(scope.split(":")[0]))
            elif source != "solar_forecast" and not db.lock_public_data_bulk(
                cur, wait=False
            ):
                return "busy"
        batch = db.get_public_data_hold(cur, batch_id, lock=True)
        if batch["decision"] is not None:
            return "conflict"
        delivery_id = quality.remember_delivery_id(cur, batch)
        forecast_release = source == "solar_forecast" and action == "release"
        if forecast_release:
            if batch["forecast_release_by"] is None:
                db.set_forecast_release_intent(cur, batch_id, reviewer)
        else:
            if batch["forecast_release_by"] is not None:
                return "conflict"
            if action == "release":
                previous, current_baseline = quality.baseline(cur, source, scope)
                if current_baseline != batch["baseline"]:
                    return "conflict"
                if source == "energie_reporter":
                    write_baseline = batch["reporter_write_baseline"]
                    if write_baseline is not None:
                        if (
                            quality.reporter_write_baseline(cur, batch["payload"])
                            != write_baseline
                        ):
                            return "conflict"
                    elif scope != "CH" and any(
                        row["bfs_number"] not in previous for row in batch["payload"]
                    ):
                        # A legacy canton hold has no evidence for rows outside
                        # its original published baseline.
                        return "conflict"
                changed = _release_municipality_data(
                    cur, source, scope, batch["payload"]
                )
                _, published_baseline = quality.baseline(cur, source, scope)
                released_fingerprint = quality.release_fingerprint(
                    source, scope, batch["rule"], published_baseline, delivery_id
                )
            db.decide_public_data_hold(
                cur,
                batch_id,
                "released" if action == "release" else "discarded",
                reviewer,
                released_fingerprint,
            )
    if forecast_release:
        return solar_forecast_cache.release_held(batch_id)
    for bfs in changed:
        invalidate_profile_cache(bfs)
    return "ok"


def _release_municipality_data(cur, source, scope, rows):
    import database as db

    if not rows:
        return []
    if source == "elcom":
        bfs = int(scope.split(":")[0])
        # A historical tariff approval must not replace a newer profile projection.
        cur_tariffs = db.public_data_baseline(cur, source, f"{bfs}:9999")
        if any(row["year"] > rows[0]["year"] for row in cur_tariffs):
            db.save_elcom_tariffs(rows, cur=cur)
            return [bfs]
        by_bfs = {bfs: rows}
    else:
        by_bfs = {row["bfs_number"]: row for row in rows}

    changed = []
    for bfs, row in sorted(by_bfs.items()):
        if source != "elcom":
            db.lock_municipality_refresh(cur, bfs)
        if source == "sonnendach":
            if not db.save_sonnendach_municipal(row, cur=cur):
                raise RuntimeError("Sonnendach release failed")
            if not db.get_municipality_profile(bfs, cur=cur):
                continue
        result = {
            "bfs_number": bfs,
            "sources": {
                "energie_reporter": "fetch_failed",
                "sonnendach": "fetch_failed",
                source: "ok",
            },
        }
        _persist_municipality_refresh(
            cur,
            result,
            row if source == "elcom" else None,
            row if source == "energie_reporter" else None,
            row if source == "sonnendach" else None,
            source_only=True,
        )
        if result.get("persistence") == "profile_write_failed" or (
            source == "elcom" and result["sources"]["elcom"]["saved"] != len(row)
        ):
            raise RuntimeError("Public data release failed")
        changed.append(bfs)
    return changed
