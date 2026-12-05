# SPDX-License-Identifier: AGPL-3.0-or-later
"""
Public data fetchers for OpenLEG.
Aggregates Swiss government open data: ElCom tariffs, Energie Reporter, Sonnendach.
All functions are pure: fetch, parse, return dict. DB persistence handled by callers.
"""

import csv
import io
import logging
import zipfile
from datetime import UTC, datetime
from math import isfinite

import requests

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
        return float(binding_value.get("value", 0))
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
        (entry for entry in data if entry.get("bfs_number") == bfs_number),
        None,
    )
    return row, "ok" if row else "missing_row"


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

    with db.municipality_refresh_transaction(bfs_number) as cur:
        if er_data is None and sd_data is None and not tariffs:
            changed = db.mark_leg_value_gap_stale(bfs_number, cur=cur)
            result["persistence"] = "skipped"
        else:
            changed = _persist_municipality_refresh(
                cur, result, tariffs, er_row, sd_row
            )
    if changed:
        invalidate_profile_cache(bfs_number)
    return result


def _persist_municipality_refresh(cur, result, tariffs, er_row, sd_row):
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
    data_sources["leg_value_gap_stale"] = gap_stale
    data_sources["elcom"] = bool(tariffs)
    if result["sources"]["energie_reporter"] != "fetch_failed":
        data_sources["energie_reporter"] = er_row is not None
    if result["sources"]["sonnendach"] != "fetch_failed":
        data_sources["sonnendach"] = sd_row is not None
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
        "leg_value_gap_chf": None if gap_stale else value_gap["annual_savings_chf"],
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
                "kanton": er_row.get("kanton", profile["kanton"]),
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
    elif sd_row and sd_row.get("potential_kwp") is not None:
        profile["solar_installed_kwp"] = sd_row.get("potential_kwp")
    try:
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

    # 1. Energie Reporter (bulk)
    er_data = fetch_energie_reporter()
    er_failed = er_data is None
    if er_failed:
        result["errors"].append({"source": "energie_reporter", "error": "fetch_failed"})
    er_by_bfs = {}
    for entry in er_data or []:
        bfs = entry.get("bfs_number")
        k = entry.get("kanton", "")
        if bfs and (not target_kanton or k.upper() == target_kanton):
            er_by_bfs[bfs] = entry
    result["energie_reporter_records"] = len(er_by_bfs)

    # 2. Sonnendach (bulk)
    sd_data = fetch_sonnendach_municipal()
    sd_failed = sd_data is None
    if sd_failed:
        result["errors"].append({"source": "sonnendach", "error": "fetch_failed"})
    sd_by_bfs = {}
    for entry in sd_data or []:
        bfs = entry.get("bfs_number")
        if bfs:
            sd_by_bfs[bfs] = entry
            db.save_sonnendach_municipal(entry)
    result["sonnendach_records"] = len(sd_by_bfs)

    # 3. Merge and save profiles
    all_bfs = set(er_by_bfs)
    all_bfs.update(
        profile["bfs_number"]
        for profile in db.get_all_municipality_profiles(kanton=target_kanton or None)
    )
    if target_kanton == "ZH":
        all_bfs.update(ZH_BFS_NUMBERS)
    er_preloaded = None if er_failed else list(er_by_bfs.values())
    sd_preloaded = None if sd_failed else list(sd_by_bfs.values())
    for bfs in sorted(all_bfs):
        try:
            municipal = refresh_municipality(
                bfs,
                year=year,
                _energie_reporter=er_preloaded,
                _sonnendach=sd_preloaded,
            )
            persistence = municipal.get("persistence")
            if persistence == "profile_write_failed":
                result["errors"].append({"bfs": bfs, "error": persistence})
            if persistence in {"skipped", "profile_write_failed"}:
                continue
            result["municipalities"] += 1
        except Exception:
            logger.error("[PUBLIC_DATA] Municipality refresh failed for BFS %s", bfs)
            result["errors"].append({"bfs": bfs, "error": "refresh_failed"})

    return result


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
