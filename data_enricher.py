# SPDX-License-Identifier: AGPL-3.0-or-later
import dataclasses
import hashlib
import json
import math
import re

import numpy as np
import requests

# Importiere Profil-Generator aus ml_models
import ml_models
import security_utils
from cantons import SWISS_CANTONS

# --- API-Endpunkte ---
GEO_API_URL = "https://api3.geo.admin.ch/rest/services/api/SearchServer"
SOLAR_API_URL = "https://api3.geo.admin.ch/rest/services/api/MapServer"
SOLAR_LAYER_ID = "ch.bfe.solarenergie-eignung-daecher"
SOLAR_QUERY_EXTENT = "5.5,45.5,10.8,48.0"
SOLAR_PAGE_SIZE = 200
SOLAR_MAX_PAGES = 20
MUNICIPALITY_LAYER = "ch.swisstopo.swissboundaries3d-gemeinde-flaeche.fill"


class AddressUpstreamUnavailable(Exception):
    """A required address data source could not supply a usable response."""


def _lookup_results(response, *, strict):
    response.raise_for_status()
    results = response.json().get("results", None if strict else [])
    # Legacy callers keep their lenient handling of malformed payloads.
    if strict and not isinstance(results, list):
        raise AddressUpstreamUnavailable
    return results


def _is_number(value):
    """A finite JSON number; JSON can still decode 1e999 to infinity."""
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:  # an integer too large for a float
        return False


def _postcode(value):
    """A postcode as the public schema types it: integer, string or None."""
    if isinstance(value, str) or (
        isinstance(value, int) and not isinstance(value, bool)
    ):
        return value
    return None


def _normalize_address_suggestions(suggestions):
    """Return the public address-suggestion field set with safe labels."""
    normalized = []
    for suggestion in suggestions:
        if not isinstance(suggestion, dict):
            continue
        raw_label = suggestion.get("label")
        if not isinstance(raw_label, str):
            continue
        label = security_utils.sanitize_string(raw_label, max_length=200)
        if not label:
            continue
        normalized.append(
            {
                "label": label,
                # JSON has no infinity, and the schema allows null coordinates.
                "lat": lat if _is_number(lat := suggestion.get("lat")) else None,
                "lon": lon if _is_number(lon := suggestion.get("lon")) else None,
                "plz": _postcode(suggestion.get("plz")),
            }
        )
    return normalized


def _get_mock_address_suggestions(query_string):
    """Deterministic offline stand-in used only on a live-suggest outage."""
    return [{"label": query_string, "lat": None, "lon": None, "plz": None}]


@dataclasses.dataclass(frozen=True)
class AddressSuggestionOutcome:
    """Immutable domain result of resolving an address-suggestion query.

    source: where the suggestions came from ("live" or "mock").
    live_status: semantic live-source state ("success", "no_match",
    "malformed", "upstream_failure") — never an HTTP code.
    """

    suggestions: tuple
    source: str
    live_status: str

    def __post_init__(self):
        object.__setattr__(self, "suggestions", tuple(self.suggestions))


def resolve_address_suggestions(
    query_string, *, limit, plz_ranges, allow_mock=True, strict=False
):
    """Resolve an address query to an AddressSuggestionOutcome.

    When enabled, a live outage falls back to the deterministic offline adapter with
    source="mock" and the outage preserved as live_status="upstream_failure";
    an empty live result stays source="live" with live_status="no_match";
    live results that are non-empty but survive normalization to nothing
    stay source="live" with live_status="malformed". Suggestions are
    normalized here, so domain consumers only ever see validated fields.
    """
    if not query_string or len(query_string) < 2:
        return AddressSuggestionOutcome(
            suggestions=[], source="live", live_status="malformed"
        )
    raw_suggestions = get_address_suggestions(
        query_string, limit=limit, plz_ranges=plz_ranges, strict=strict
    )
    if raw_suggestions is None:
        return AddressSuggestionOutcome(
            suggestions=_normalize_address_suggestions(
                _get_mock_address_suggestions(query_string)
            )
            if allow_mock
            else (),
            source="mock" if allow_mock else "live",
            live_status="upstream_failure",
        )
    suggestions = _normalize_address_suggestions(raw_suggestions)
    if raw_suggestions and not suggestions:
        return AddressSuggestionOutcome(
            suggestions=[], source="live", live_status="malformed"
        )
    return AddressSuggestionOutcome(
        suggestions=suggestions,
        source="live",
        live_status="success" if suggestions else "no_match",
    )


def public_address_suggestions(outcome):
    """Return the JSON-safe public suggestion fields for HTTP adapters."""
    return _normalize_address_suggestions(outcome.suggestions)


@dataclasses.dataclass(frozen=True)
class AddressProfileOutcome:
    """Immutable domain result of resolving an address energy profile.

    source: where the estimates came from ("live" or "mock").
    live_status: semantic live-source state ("success", "no_match",
    "upstream_failure") — never an HTTP code.
    """

    estimates: dict
    profiles: object
    source: str
    live_status: str

    def __post_init__(self):
        if self.profiles is None:
            object.__setattr__(self, "profiles", ())


def resolve_address_profile(address, *, allow_mock=True, strict=False):
    """Resolve an address to an AddressProfileOutcome.

    The live resolver runs once. In strict mode a failed or incomplete source
    lookup reports live_status="upstream_failure" instead of partial live
    data; otherwise a failed solar lookup counts as no solar potential.
    Successful estimates return source="live" with live_status="success";
    no estimates give live_status="no_match". With allow_mock, a miss or an
    outage falls back once to the deterministic mock builder with
    source="mock"; live_status keeps the reason.
    """
    try:
        estimates, profiles = get_energy_profile_for_address(address, strict=strict)
        live_status = "success" if estimates else "no_match"
    except Exception:
        # A failed source lookup raises AddressUpstreamUnavailable; anything
        # else from the live run counts as an outage too. The message is not
        # logged because it can quote the address.
        estimates, profiles = None, None
        live_status = "upstream_failure"
    if not estimates and allow_mock:
        estimates, profiles = get_mock_energy_profile_for_address(address)
        return AddressProfileOutcome(
            estimates=estimates,
            profiles=profiles,
            source="mock",
            live_status=live_status,
        )
    return AddressProfileOutcome(
        estimates=estimates,
        profiles=profiles,
        source="live",
        live_status=live_status,
    )


# --- Mock-Funktionen (Simulation von GWR/MOFIS-Datenbanken) ---
def mock_get_gwr_data(lat, lon, plz):
    """Simuliert eine GWR-Abfrage basierend auf PLZ"""
    if plz in [5430, 5432]:
        return "EFH", 1, 160  # Wettingen/Neuenhof
    elif plz == 5400:
        return "MFH", 8, 700  # City centre
    else:
        return "EFH", 1, 150  # Default


def mock_get_plz_stats(plz):
    """Simuliert eine Statistik-Abfrage (EV-Dichte, Kaufkraft)"""
    if plz == 5400:
        return 15.0, 1.2  # City centre
    elif plz == 5430:
        return 10.0, 1.0  # Wettingen
    else:
        return 5.0, 0.9  # Umland


# --- Echte API-Funktionen (Opendata) ---
def _plz_in_ranges(plz_int, plz_ranges=None):
    """Check an optional tenant postcode restriction."""
    if plz_ranges is None:
        return 1000 <= plz_int <= 9999
    return any(lo <= plz_int <= hi for lo, hi in plz_ranges)


def get_address_suggestions(query_string, limit=10, plz_ranges=None, *, strict=False):
    """Fragt Swisstopo API ab, um Adressvorschläge zu erhalten (gefiltert nach PLZ-Bereichen).

    Returns a list of suggestion dicts; an empty list means the query
    genuinely matched nothing. Returns None when the upstream request
    fails, so callers can distinguish an outage from no matches and must
    not treat None as an empty result.
    """
    if not query_string or len(query_string) < 2:
        return []

    # Erhöhe Limit für API, da wir nachher filtern
    params = {"searchText": query_string, "type": "locations", "limit": limit * 3}
    try:
        response = requests.get(GEO_API_URL, params=params, timeout=5)
        results = _lookup_results(response, strict=strict)

        suggestions = []
        for result in results:
            attrs = result.get("attrs", {})
            label = attrs.get("label")
            if not isinstance(label, str):
                label = ""

            # Filter by PLZ ranges
            plz = attrs.get("plz")
            if plz:
                try:
                    plz_int = int(plz)
                    if not _plz_in_ranges(plz_int, plz_ranges):
                        continue
                except (ValueError, TypeError, OverflowError):
                    plz_match = re.search(r"\b(\d{4})\b", label)
                    if not plz_match:
                        continue
                    plz_int = int(plz_match.group(1))
                    if not _plz_in_ranges(plz_int, plz_ranges):
                        continue
            else:
                plz_match = re.search(r"\b(\d{4})\b", label)
                if not plz_match:
                    continue
                plz_int = int(plz_match.group(1))
                if not _plz_in_ranges(plz_int, plz_ranges):
                    continue

            # Entferne HTML-Tags aus dem Label
            if label:
                clean_label = re.sub(r"<[^>]+>", "", label)
                suggestions.append(
                    {
                        "label": clean_label,
                        "lat": attrs.get("lat"),
                        "lon": attrs.get("lon"),
                        "plz": plz_int,
                    }
                )

                if len(suggestions) >= limit:
                    break

        return suggestions
    except Exception:
        print("  [GEO FEHLER bei Vorschlägen] Adresssuche fehlgeschlagen.")
        return None


def get_coordinates_from_address(address_string, *, strict=False):
    """Fragt Swisstopo API ab, um Adresse in LV95-Koordinaten umzuwandeln."""
    print("[GEO] Suche Koordinaten.")
    params = {"searchText": address_string, "type": "locations", "limit": 1}
    try:
        response = requests.get(GEO_API_URL, params=params, timeout=5)
        results = _lookup_results(response, strict=strict)
        if not results:
            print("  [GEO FEHLER] Adresse nicht gefunden.")
            return None, None, None
        attrs = results[0]["attrs"]
        if strict and not (
            _is_number(attrs.get("lat")) and _is_number(attrs.get("lon"))
        ):
            # A hit without coordinates is an incomplete answer, not a miss.
            raise AddressUpstreamUnavailable
        # LV95 Koordinaten (Y = lat, X = lon)
        plz = _postcode(attrs.get("plz"))
        if not plz:
            # Versuche PLZ aus dem Label zu extrahieren
            label = attrs.get("label")
            plz_match = (
                re.search(r"\b(\d{4})\b", label) if isinstance(label, str) else None
            )
            plz = int(plz_match.group(1)) if plz_match else None
        return attrs["lat"], attrs["lon"], plz
    except Exception:
        print("  [GEO FEHLER] Koordinatensuche fehlgeschlagen.")
        if strict:
            raise AddressUpstreamUnavailable from None
        return None, None, None


def get_municipality_from_coords(lat, lon, *, strict=False):
    """Resolve a WGS84 point to its current political municipality."""
    params = {
        "geometry": f"{lon},{lat}",
        "geometryType": "esriGeometryPoint",
        "sr": 4326,
        "layers": f"all:{MUNICIPALITY_LAYER}",
        "tolerance": 1,
        "mapExtent": f"{lon - 0.02},{lat - 0.02},{lon + 0.02},{lat + 0.02}",
        "imageDisplay": "800,600,96",
        "returnGeometry": "false",
    }
    try:
        response = requests.get(
            "https://api3.geo.admin.ch/rest/services/api/MapServer/identify",
            params=params,
            timeout=5,
        )
        results = _lookup_results(response, strict=strict)
        if strict and not all(
            isinstance(item, dict)
            and isinstance(item.get("attributes"), dict)
            and isinstance(item["attributes"].get("is_current_jahr"), bool)
            for item in results
        ):
            # Rows must say whether they are current; historical rows are a miss.
            raise AddressUpstreamUnavailable
        current = next(
            (
                item
                for item in results
                if item.get("attributes", {}).get("is_current_jahr") is True
            ),
            None,
        )
        if not current:
            return None
        attrs = current.get("attributes", {})
        bfs_number = attrs.get("gde_nr")
        name = security_utils.sanitize_string(
            str(attrs.get("gemname") or attrs.get("label") or ""), max_length=120
        )
        canton = str(attrs.get("kanton") or "").strip().upper()
        if not bfs_number or not name or canton not in SWISS_CANTONS:
            if strict:
                raise AddressUpstreamUnavailable
            return None
        return {
            "bfs_number": int(bfs_number),
            "municipality_name": name,
            "canton": canton,
        }
    except Exception:
        print("  [GEO FEHLER bei Gemeinde] Gemeindesuche fehlgeschlagen.")
        if strict:
            raise AddressUpstreamUnavailable from None
        return None


def get_pv_potential_from_coords(lat, lon, *, strict=False):
    """Fragt BFE Sonnendach API ab, um PV-Potenzial (basierend auf Luftbildern) zu erhalten."""
    print("[GEO] Suche PV-Potenzial.")
    geometry = f"{lon},{lat}"  # API erwartet X,Y (lon,lat)
    params = {
        "geometry": geometry,
        "geometryType": "esriGeometryPoint",
        "sr": 4326,
        "mapExtent": f"{lon - 0.001},{lat - 0.001},{lon + 0.001},{lat + 0.001}",
        "imageDisplay": "500,500,96",
        "tolerance": 2,
        "returnGeometry": "false",
        "layers": f"all:{SOLAR_LAYER_ID}",
    }
    try:
        response = requests.get(f"{SOLAR_API_URL}/identify", params=params, timeout=5)
        results = _lookup_results(response, strict=strict)
        if not results:
            print("  [GEO FEHLER] Kein Gebäude für PV-Potenzial gefunden.")
            return 0, 0
        building_id = results[0]["attributes"].get("building_id")
        if building_id is None:
            print("  [GEO FEHLER] Keine Gebäude-ID für PV-Potenzial gefunden.")
            if strict:
                raise AddressUpstreamUnavailable
            return 0, 0
        building_id = int(building_id)

        roof_facets = {}
        for page_number in range(SOLAR_MAX_PAGES):
            response = requests.get(
                f"{SOLAR_API_URL}/identify",
                params={
                    "geometry": SOLAR_QUERY_EXTENT,
                    "geometryType": "esriGeometryEnvelope",
                    "sr": 4326,
                    "mapExtent": params["mapExtent"],
                    "imageDisplay": params["imageDisplay"],
                    "tolerance": 0,
                    "returnGeometry": "false",
                    "layers": f"all:{SOLAR_LAYER_ID}",
                    "layerDefs": json.dumps(
                        {SOLAR_LAYER_ID: f"building_id = {building_id}"}
                    ),
                    "limit": SOLAR_PAGE_SIZE,
                    "offset": page_number * SOLAR_PAGE_SIZE,
                },
                timeout=5,
            )
            page = _lookup_results(response, strict=strict)
            previous_count = len(roof_facets)
            for facet in page:
                feature_id = facet.get("featureId")
                if feature_id is None:
                    print("  [GEO FEHLER] Unvollständige PV-Daten erhalten.")
                    if strict:
                        raise AddressUpstreamUnavailable
                    return 0, 0
                if strict and not _is_number(
                    (facet.get("attributes") or {}).get("stromertrag")
                ):
                    # A facet without a yield would count as 0 kWh.
                    raise AddressUpstreamUnavailable
                roof_facets[feature_id] = facet
            if len(page) < SOLAR_PAGE_SIZE:
                break
            if len(roof_facets) == previous_count:
                print("  [GEO FEHLER] PV-Seitenabfrage macht keinen Fortschritt.")
                if strict:
                    raise AddressUpstreamUnavailable
                return 0, 0
        else:
            print("  [GEO FEHLER] Zu viele PV-Dachflächen für sichere Summierung.")
            if strict:
                raise AddressUpstreamUnavailable
            return 0, 0

        if strict and not roof_facets:
            # The building exists, so an empty facet list is incomplete data.
            raise AddressUpstreamUnavailable
        # 'stromertrag' = Jährliche Stromproduktion je Dachfläche (kWh)
        potential_kwh_pa = sum(
            facet.get("attributes", {}).get("stromertrag", 0) or 0
            for facet in roof_facets.values()
        )
        if not math.isfinite(potential_kwh_pa):
            # Finite yields can still overflow when added up. The handler
            # below turns this into an outage, or zero in lenient mode.
            raise AddressUpstreamUnavailable
        # Heuristik: 1 kWp produziert ca. 1000 kWh/a
        potential_kwp = potential_kwh_pa / 1000.0
        print(
            f"  [GEO OK] -> Produktion: {potential_kwh_pa} kWh/a ({potential_kwp:.1f} kWp)"
        )
        return potential_kwh_pa, potential_kwp
    except Exception:
        print("  [GEO FEHLER] PV-Abfrage fehlgeschlagen.")
        if strict:
            raise AddressUpstreamUnavailable from None
        return 0, 0


# --- Schätz-Funktionen (Logik) ---
def estimate_consumption_kwh(
    building_type, num_apartments, energy_surface_m2, plz_stats
):
    """Schätzt Grundverbrauch (ohne EV/WP) basierend auf GWR-Typ."""
    if building_type == "EFH":
        consumption = 4500
    elif building_type == "MFH":
        consumption = num_apartments * 2500
    else:
        consumption = energy_surface_m2 * 20  # Gewerbe-Heuristik
    consumption *= plz_stats[1]  # Kaufkraft-Index
    return consumption


def estimate_ev_kwh(building_type, plz_stats):
    """Schätzt wahrscheinlichen EV-Ladebedarf."""
    ev_penetration, income_index = plz_stats
    probability = 0.0
    if (
        building_type == "EFH"
    ):  # EFH hat höhere Wahrscheinlichkeit für private Ladestation
        probability = (ev_penetration / 100.0) * income_index

    if np.random.rand() < probability:
        print(f"  [ESTIMATE] EV-Bedarf: Ja (Chance: {probability * 100:.1f}%)")
        return 2500.0  # EV-Jahresbedarf
    print(f"  [ESTIMATE] EV-Bedarf: Nein (Chance: {probability * 100:.1f}%)")
    return 0.0


# --- Haupt-Wrapper-Funktionen ---


def get_energy_profile_for_address(address_string, *, strict=False):
    """
    Haupt-Workflow (ECHTE API-AUFRUFE): Nimmt eine Adresse und gibt ein Profil-Dict zurück.
    """
    # Bereinige Adresse: entferne HTML-Tags und extra Whitespace (ohne Regex)
    out = []
    in_tag = False
    for ch in address_string:
        if ch == "<":
            in_tag = True
        elif ch == ">":
            in_tag = False
        elif not in_tag:
            out.append(ch)
    clean_address = "".join(out).strip()
    print("--- [ENRICHER] Starte ECHTE Analyse ---")

    # 0. Eindeutige ID generieren (aus Adresse gehasht)
    building_id = hashlib.md5(clean_address.encode()).hexdigest()[:10]

    # 1. Adresse -> Koordinaten (Echte API)
    lookup_options = {"strict": True} if strict else {}
    lat, lon, plz = get_coordinates_from_address(clean_address, **lookup_options)
    if not lat:
        print("  [ENRICHER] Keine Koordinaten gefunden.")
        return None, None

    municipality = get_municipality_from_coords(lat, lon, **lookup_options)
    if not municipality:
        print("  [ENRICHER] Keine Gemeindezuordnung gefunden.")
        return None, None

    # 2. Koordinaten -> PV-Potenzial (Echte API)
    _pv_kwh_pa, pv_kwp = get_pv_potential_from_coords(lat, lon, **lookup_options)

    # 3. Statistische Daten (Simulierte DB)
    gwr_data = mock_get_gwr_data(lat, lon, plz)
    plz_stats = mock_get_plz_stats(plz)

    # 4. Jahreswerte schätzen
    base_consumption_kwh_pa = estimate_consumption_kwh(
        gwr_data[0], gwr_data[1], gwr_data[2], plz_stats
    )
    ev_kwh_pa = estimate_ev_kwh(gwr_data[0], plz_stats)

    final_estimates = {
        "building_id": building_id,
        "address": clean_address,  # Verwende bereinigte Adresse
        "plz": plz,
        "lat": lat,
        "lon": lon,
        "building_type": gwr_data[0],
        "annual_consumption_kwh": base_consumption_kwh_pa + ev_kwh_pa,
        "potential_pv_kwp": pv_kwp,
        **municipality,
    }

    # 5. Profile generieren (aus ml_models.py importiert)
    final_profiles = ml_models.generate_mock_profiles(
        annual_consumption_kwh=base_consumption_kwh_pa + ev_kwh_pa,
        potential_pv_kwp=pv_kwp,
    )

    print("--- [ENRICHER] Analyse abgeschlossen ---")
    return final_estimates, final_profiles


def get_mock_energy_profile_for_address(address_string):
    """
    (Schnell) Entwicklungs-Funktion: Überspringt externe APIs und gibt
    schnell plausible, zufällige Mock-Daten zurück.
    """
    print("--- [MOCK ENRICHER] Starte MOCK-Analyse ---")

    # 0. Eindeutige ID
    building_id = hashlib.md5(address_string.encode()).hexdigest()[:10]

    # 1. Mock-Koordinaten & PLZ
    np.random.seed(len(address_string))  # Seed, damit Adresse immer gleiche Mocks gibt
    base_lat, base_lon = 47.473, 8.308
    lat = base_lat + np.random.randn() * 0.005
    lon = base_lon + np.random.randn() * 0.005
    plz = int(np.random.choice([5400, 5430, 5432]))  # Als int

    # 2. Mock-Schätzungen
    building_type = np.random.choice(["EFH", "MFH"], p=[0.7, 0.3])
    annual_consumption_kwh = float(np.random.randint(4000, 20000))
    potential_pv_kwp = float(np.random.randint(0, 30))

    final_estimates = {
        "building_id": building_id,
        "address": address_string,
        "plz": plz,
        "lat": lat,
        "lon": lon,
        "building_type": building_type,
        "annual_consumption_kwh": annual_consumption_kwh,
        "potential_pv_kwp": potential_pv_kwp,
    }

    # 3. Profile generieren
    final_profiles = ml_models.generate_mock_profiles(
        annual_consumption_kwh=annual_consumption_kwh, potential_pv_kwp=potential_pv_kwp
    )

    print("--- [MOCK ENRICHER] Analyse abgeschlossen ---")
    return final_estimates, final_profiles


if __name__ == "__main__":
    print("Dieses Skript ist ein Modul und sollte von app.py importiert werden.")
    print("Testaufruf der ECHTEN API mit 'Bundesplatz, 3011 Bern':")
    estimates, _ = get_energy_profile_for_address("Bundesplatz, 3011 Bern")
    # Profile data stays out of stdout; only report whether the call worked.
    print("Testaufruf erfolgreich." if estimates else "Testaufruf ohne Ergebnis.")
