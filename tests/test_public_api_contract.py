# SPDX-License-Identifier: AGPL-3.0-or-later
"""The committed public contract is served unchanged at the HTTP boundary."""

import json
import shlex
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import urlsplit

import pytest
import requests

import data_enricher
from tests.test_app_organic_routes import full_app_module as organic_app_module

full_app_module = organic_app_module

ROOT = Path(__file__).resolve().parents[1]


def test_public_contract_is_served_as_json(client):
    response = client.get("/api/v1/openapi.json")
    assert response.status_code == 200
    assert response.mimetype == "application/json"
    assert response.get_json() == json.loads(
        (ROOT / "docs/openapi/public-v1.json").read_text()
    )
    assert response.get_json()["openapi"] == "3.1.0"


def test_documented_municipality_tariff_example(client, mock_db):
    examples = (ROOT / "docs/api-examples.md").read_text()
    section = examples.split("## Tariffs\n", 1)[1].split("\n## ", 1)[0]
    command, url = shlex.split(section.split("```bash\n", 1)[1].split("```", 1)[0])
    assert command == "curl"
    method = "get"  # curl with just a URL sends GET.
    url = urlsplit(url)

    spec_response = client.get("/api/v1/openapi.json")
    assert spec_response.status_code == 200
    spec = spec_response.get_json()
    path = "/municipalities/{bfs}/tariffs"
    assert method in spec["paths"][path]
    assert url.path == spec["servers"][0]["url"] + path.format(bfs=261)

    # api_public keeps the database module it was first imported with.
    with patch("api_public.db", mock_db):
        response = client.open(url.path, query_string=url.query, method=method.upper())
    assert response.status_code == 200
    payload = response.get_json()
    assert payload["bfs_number"] == 261
    assert payload["count"] == len(payload["tariffs"]) == 2
    assert {row["year"] for row in payload["tariffs"]} == {2026}
    mock_db.get_elcom_tariffs.assert_called_once_with(261, year=2026, strict=True)


def test_public_routes_match_contract_in_both_directions(full_app_module):
    import re

    app = full_app_module.web
    spec = app.test_client().get("/api/v1/openapi.json").get_json()
    routes = {
        (method.lower(), re.sub(r"<(?:[^:<>]+:)?([^<>]+)>", r"{\1}", rule.rule))
        for rule in app.url_map.iter_rules()
        if rule.rule.startswith("/api/v1/") and rule.rule != "/api/v1/docs"
        for method in rule.methods - {"HEAD", "OPTIONS"}
    }
    documented = {
        (method, "/api/v1" + path)
        for path, operations in spec["paths"].items()
        for method in operations
        if method
        in {"get", "post", "put", "patch", "delete", "options", "head", "trace"}
    }
    assert routes == documented, (
        f"Undocumented routes: {routes - documented}; "
        f"Stale operations: {documented - routes}"
    )


def test_every_operation_documents_response_schemas(client):
    spec = client.get("/api/v1/openapi.json").get_json()
    for path, operations in spec["paths"].items():
        for method, operation in operations.items():
            for status, response in operation["responses"].items():
                assert (
                    response.get("content", {})
                    .get("application/json", {})
                    .get("schema")
                ), (path, method, status)


def test_public_contract_is_valid_openapi(client):
    from openapi_spec_validator import validate

    validate(client.get("/api/v1/openapi.json").get_json())


def test_docs_load_served_contract(client):
    html = client.get("/api/v1/docs").get_data(as_text=True)
    assert '"/api/v1/openapi.json"' in html
    assert "loadApiReference(" in html
    assert "const spec =" not in html
    assert "openapi:" not in html


def test_release_image_packages_contract():
    dockerfile = (ROOT / "Dockerfile").read_text()
    assert "COPY docs/openapi/ docs/openapi/" in dockerfile


@pytest.mark.parametrize(
    ("path", "parameter", "payloads"),
    [
        ("suggest", "q", []),
        ("profile", "address", []),
        ("profile", "address", [{"attrs": {"lat": 47.5, "lon": 8.3}}]),
        (
            "profile",
            "address",
            [
                {"attrs": {"lat": 47.5, "lon": 8.3}},
                {
                    "attributes": {
                        "is_current_jahr": True,
                        "gde_nr": 4021,
                        "gemname": "Baden",
                        "kanton": "AG",
                    }
                },
            ],
        ),
    ],
)
def test_address_upstream_outage_is_unavailable(
    client, validate_public_api_responses, capsys, caplog, path, parameter, payloads
):
    address = "Example Address 12"
    upstream = [Mock(**{"json.return_value": {"results": [row]}}) for row in payloads]
    upstream.append(requests.Timeout(f"Upstream request failed for {address}"))
    with patch("data_enricher.requests.get", side_effect=upstream):
        response = client.get(
            f"/api/v1/address/{path}", query_string={parameter: address}
        )

    assert response.status_code == 503
    assert response.get_json() == {
        "error": "Address lookup unavailable",
        "source": "live",
        "live_status": "upstream_failure",
        "code": "unavailable",
        "retryable": True,
    }
    captured = capsys.readouterr()
    assert address not in captured.out + captured.err + caplog.text


_LIVE_PROFILE, _ = data_enricher.get_mock_energy_profile_for_address("Bundesplatz 1")
_LIVE_SUGGESTION = {"label": "Bundesplatz 1, Bern", "lat": 46.95, "lon": 7.44}
_OUTAGE = data_enricher.AddressUpstreamUnavailable()


@pytest.mark.parametrize(
    ("live", "mock_fallback", "status", "source", "live_status"),
    [
        ([_LIVE_SUGGESTION], False, 200, "live", "success"),
        ([], False, 200, "live", "no_match"),
        ([], True, 200, "live", "no_match"),
        (None, True, 200, "mock", "upstream_failure"),
        (None, False, 503, "live", "upstream_failure"),
    ],
)
def test_address_suggest_reports_its_provenance(
    client,
    validate_public_api_responses,
    monkeypatch,
    live,
    mock_fallback,
    status,
    source,
    live_status,
):
    monkeypatch.setitem(
        client.application.config, "PUBLIC_ADDRESS_MOCK_FALLBACK", mock_fallback
    )
    with patch("data_enricher.get_address_suggestions", return_value=live):
        response = client.get("/api/v1/address/suggest?q=Bundesplatz")

    body = response.get_json()
    assert response.status_code == status
    assert (body["source"], body["live_status"]) == (source, live_status)
    if status == 200:
        assert bool(body["suggestions"]) == (live_status != "no_match")


@pytest.mark.parametrize(
    ("live", "mock_fallback", "status", "source", "live_status"),
    [
        ((_LIVE_PROFILE, None), False, 200, "live", "success"),
        ((None, None), False, 404, "live", "no_match"),
        ((None, None), True, 200, "mock", "no_match"),
        (_OUTAGE, True, 200, "mock", "upstream_failure"),
        (_OUTAGE, False, 503, "live", "upstream_failure"),
    ],
)
def test_address_profile_reports_its_provenance(
    client,
    validate_public_api_responses,
    monkeypatch,
    live,
    mock_fallback,
    status,
    source,
    live_status,
):
    monkeypatch.setitem(
        client.application.config, "PUBLIC_ADDRESS_MOCK_FALLBACK", mock_fallback
    )
    outcome = {"side_effect": live} if live is _OUTAGE else {"return_value": live}
    with patch("data_enricher.get_energy_profile_for_address", **outcome):
        response = client.get("/api/v1/address/profile?address=Bundesplatz%201")

    body = response.get_json()
    assert response.status_code == status
    assert (body["source"], body["live_status"]) == (source, live_status)
    if status == 200:
        assert body["building_id"]


def test_additional_public_responses(client, validate_public_api_responses):
    from unittest.mock import patch

    with (
        patch("homepage_view_model.db.get_stats", return_value={"total_buildings": 7}),
        patch("homepage_view_model.Ranking.load") as ranking,
    ):
        ranking.return_value.national.return_value = []
        assert client.get("/api/v1/site/home").get_json()["stats"] == {
            "registered_buildings": 7
        }

    with patch(
        "data_enricher.get_address_suggestions",
        return_value=[{"label": "Bundesplatz 1, Bern", "lat": 46.95, "lon": 7.44}],
    ):
        assert client.get("/api/v1/address/suggest?q=Bundesplatz").status_code == 200

    estimates, _ = data_enricher.get_mock_energy_profile_for_address("Bundesplatz 1")
    with patch(
        "data_enricher.get_energy_profile_for_address",
        return_value=(estimates, None),
    ):
        assert (
            client.get("/api/v1/address/profile?address=Bundesplatz").status_code == 200
        )
    assert client.get("/api/v1/address/profile").status_code == 400
    with (
        patch(
            "data_enricher.get_energy_profile_for_address", return_value=(None, None)
        ),
        patch(
            "data_enricher.get_mock_energy_profile_for_address",
            return_value=(None, None),
        ),
    ):
        assert client.get("/api/v1/address/profile?address=missing").status_code == 404

    assert client.post("/api/v1/leg/cluster", json={}).status_code == 400
    assert (
        client.post(
            "/api/v1/leg/cluster",
            json={"buildings": [{"lat": 47.37, "lon": 8.54}] * 301},
        ).status_code
        == 413
    )
    assert (
        client.post(
            "/api/v1/leg/cluster",
            json={
                "buildings": [
                    {
                        "building_id": str(i),
                        "lat": 47.37,
                        "lon": 8.54,
                        "annual_consumption_kwh": 4500,
                        "potential_pv_kwp": 5,
                    }
                    for i in range(2)
                ]
            },
        ).status_code
        == 200
    )
    with patch("ml_models.find_optimal_communities", side_effect=RuntimeError("test")):
        assert (
            client.post(
                "/api/v1/leg/cluster",
                json={
                    "buildings": [
                        {
                            "building_id": str(i),
                            "lat": 47.37,
                            "lon": 8.54,
                            "annual_consumption_kwh": 4500,
                            "potential_pv_kwp": 5,
                        }
                        for i in range(2)
                    ]
                },
            ).status_code
            == 500
        )


def test_french_docs_translate_every_displayed_contract_string(full_app_module):
    """New spec prose must have a translation and reach the rendered reference."""
    import gettext
    import subprocess

    spec = json.loads((ROOT / "docs/openapi/public-v1.json").read_text())
    displayed = {spec["info"]["title"], spec["info"]["description"]}
    for operations in spec["paths"].values():
        for operation in operations.values():
            displayed.add(operation["summary"])
            displayed.update(
                parameter["description"]
                for parameter in operation.get("parameters", [])
                if parameter.get("description")
            )
            displayed.update(
                response["description"] for response in operation["responses"].values()
            )

    response = full_app_module.web.test_client().get("/api/v1/docs?lang=fr-CH")
    assert response.status_code == 200
    assert response.headers["Content-Language"] == "fr-CH"
    rendered = subprocess.run(
        ["node", str(ROOT / "tests/js/render_api_reference.cjs")],
        input=json.dumps({"html": response.get_data(as_text=True), "spec": spec}),
        text=True,
        capture_output=True,
        check=True,
    )
    texts = json.loads(rendered.stdout)
    catalog = gettext.translation("messages", ROOT / "translations", ["fr_CH"])
    for source in sorted(displayed):
        translated = catalog.gettext(source)
        assert translated != source, f"Missing French translation: {source}"
        assert any(translated in text for text in texts), (
            f"French reference did not render {source!r} as {translated!r}"
        )


@pytest.mark.parametrize(
    ("path", "collection", "field", "value", "wire_value"),
    [
        ("/site/rankings", "rankings", "pv_score_pct", "77.00", "77.00"),
        ("/site/rankings", "rankings", "display_score", "77.00", "77.0"),
        ("/site/rankings", "rankings", "pv_untapped_kw", "230.50", "230.50"),
        ("/site/rankings/movers", "movers", "score_now", "77.0000", "77.0000"),
        ("/site/rankings/movers", "movers", "score_prev", "78.2500", "78.2500"),
        ("/site/rankings/movers", "movers", "delta", "-1.2500", "-1.2500"),
        ("/site/home", "best", "score", "77.00", "77.0"),
        ("/site/home", "needs_action", "score", "77.00", "77.0"),
    ],
)
def test_decimal_store_metrics_match_public_contract(
    client, validate_public_api_responses, path, collection, field, value, wire_value
):
    # Keep ranking/domain code and Flask serialization real; replace only storage.
    store_field = "pv_score_pct" if field in {"display_score", "score"} else field
    rows = [
        {
            "bfs_number": bfs,
            "name": f"Gemeinde {bfs}",
            "kanton": "ZH",
            "population": 1000,
            "pv_score_pct": 77,
            "pv_untapped_kw": 230,
            "year": 2025,
            "score_now": 77,
            "score_prev": 78.25,
            "delta": -1.25,
            store_field: Decimal(value),
        }
        for bfs in range(1, 7)
    ]
    with (
        patch("store.ranking.get_pv_profiles", return_value=rows),
        patch("store.ranking.get_pv_movers", return_value=rows),
        patch("homepage_view_model.db.get_stats", return_value={"total_buildings": 7}),
    ):
        response = client.get("/api/v1" + path)
    assert response.status_code == 200
    payload = response.get_json()
    if path == "/site/home":
        payload = payload["ranking"]
    assert payload[collection][0][field] == wire_value


_COORDINATES = {"attrs": {"lat": 47.5, "lon": 8.3, "plz": 5400}}
_MUNICIPALITY = {
    "attributes": {
        "is_current_jahr": True,
        "gde_nr": 4021,
        "gemname": "Baden",
        "kanton": "AG",
    }
}


@pytest.mark.parametrize(
    "payloads",
    [
        pytest.param([{"attrs": {"lat": None, "lon": 8.3, "plz": 5400}}], id="lat"),
        pytest.param([_COORDINATES, {}], id="municipality-row"),
        pytest.param(
            [_COORDINATES, {"attributes": {"gde_nr": 4021}}], id="municipality-year"
        ),
        pytest.param(
            [
                _COORDINATES,
                _MUNICIPALITY,
                {"attributes": {"building_id": 123}},
                {"featureId": 1, "attributes": {"building_id": 123}},
            ],
            id="solar-yield",
        ),
        pytest.param(
            [{"attrs": {"lat": float("inf"), "lon": 8.3, "plz": 5400}}],
            id="lat-infinite",
        ),
        pytest.param(
            [
                _COORDINATES,
                _MUNICIPALITY,
                {"attributes": {"building_id": 123}},
                {
                    "featureId": 1,
                    "attributes": {"building_id": 123, "stromertrag": float("inf")},
                },
            ],
            id="solar-yield-infinite",
        ),
        pytest.param(
            [
                _COORDINATES,
                _MUNICIPALITY,
                {"attributes": {"building_id": 123}},
                {
                    "featureId": 1,
                    "attributes": {"building_id": 123, "stromertrag": float("nan")},
                },
            ],
            id="solar-yield-nan",
        ),
        pytest.param(
            [_COORDINATES, _MUNICIPALITY, {"attributes": {"building_id": 123}}, None],
            id="solar-empty-page",
        ),
        pytest.param(
            [
                _COORDINATES,
                _MUNICIPALITY,
                {"attributes": {"building_id": 123}},
                [
                    {
                        "featureId": feature_id,
                        "attributes": {"building_id": 123, "stromertrag": 1e308},
                    }
                    for feature_id in (1, 2)
                ],
            ],
            id="solar-yield-overflow",
        ),
    ],
)
def test_incomplete_address_lookup_is_unavailable(
    client, validate_public_api_responses, payloads
):
    upstream = [
        Mock(
            **{
                "json.return_value": {
                    "results": []
                    if row is None
                    else row
                    if isinstance(row, list)
                    else [row]
                }
            }
        )
        for row in payloads
    ]
    with patch("data_enricher.requests.get", side_effect=upstream):
        response = client.get(
            "/api/v1/address/profile", query_string={"address": "Example Address 12"}
        )

    assert response.status_code == 503
    assert response.get_json()["live_status"] == "upstream_failure"


def test_address_suggest_hides_non_finite_coordinates(
    client, validate_public_api_responses
):
    live = [
        {"label": "Example Address 12", "lat": float("inf"), "lon": 8.3, "plz": 5400}
    ]
    with patch("data_enricher.get_address_suggestions", return_value=live):
        response = client.get("/api/v1/address/suggest?q=Example")

    assert response.status_code == 200
    assert "Infinity" not in response.get_data(as_text=True)
    suggestion = response.get_json()["suggestions"][0]
    assert (suggestion["lat"], suggestion["lon"]) == (None, 8.3)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        pytest.param("lat", 10**309, id="lat-too-large"),
        pytest.param("plz", float("inf"), id="plz-infinite"),
    ],
)
def test_address_suggest_hides_unusable_numbers(
    client, validate_public_api_responses, field, value
):
    live = [{"label": "Example Address 12", "lat": 47.5, "lon": 8.3, "plz": 5400}]
    live[0][field] = value
    with patch("data_enricher.get_address_suggestions", return_value=live):
        response = client.get("/api/v1/address/suggest?q=Example")

    assert response.status_code == 200
    assert response.get_json()["suggestions"][0][field] is None


@pytest.mark.parametrize("strict", [True, False])
def test_coordinate_lookup_ignores_a_postcode_that_is_not_a_postcode(strict):
    row = {"attrs": {"lat": 47.5, "lon": 8.3, "plz": float("inf"), "label": "5400"}}
    upstream = Mock(**{"json.return_value": {"results": [row]}})
    with patch("data_enricher.requests.get", return_value=upstream):
        assert data_enricher.get_coordinates_from_address(
            "Example Address 12", strict=strict
        ) == (47.5, 8.3, 5400)


@pytest.mark.parametrize("strict", [True, False])
def test_coordinate_lookup_keeps_coordinates_without_a_label(strict):
    row = {"attrs": {"lat": 47.5, "lon": 8.3, "plz": float("inf"), "label": None}}
    upstream = Mock(**{"json.return_value": {"results": [row]}})
    with patch("data_enricher.requests.get", return_value=upstream):
        assert data_enricher.get_coordinates_from_address(
            "Example Address 12", strict=strict
        ) == (47.5, 8.3, None)


def test_address_suggestions_skip_an_unusable_postcode_and_keep_the_rest():
    rows = [
        {"attrs": {"label": "Example Address 12 5400 Baden", "plz": float("inf")}},
        {"attrs": {"label": "Example Address 14", "plz": 5400}},
        {"attrs": {"label": None, "plz": None}},
    ]
    upstream = Mock(**{"json.return_value": {"results": rows}})
    with patch("data_enricher.requests.get", return_value=upstream):
        labels = [
            suggestion["label"]
            for suggestion in data_enricher.get_address_suggestions(
                "Example", strict=True
            )
        ]
    assert labels == ["Example Address 12 5400 Baden", "Example Address 14"]


def test_legacy_potential_treats_an_overflowing_yield_as_zero():
    facets = [
        {
            "featureId": feature_id,
            "attributes": {"building_id": 123, "stromertrag": 1e308},
        }
        for feature_id in (1, 2)
    ]
    upstream = [
        Mock(**{"json.return_value": {"results": rows}})
        for rows in ([{"attributes": {"building_id": 123}}], facets)
    ]
    with patch("data_enricher.requests.get", side_effect=upstream):
        assert data_enricher.get_pv_potential_from_coords(47.5, 8.3) == (0, 0)


def test_explicit_zero_solar_yield_is_a_live_answer(client):
    upstream = [
        Mock(**{"json.return_value": {"results": [row]}})
        for row in [
            _COORDINATES,
            _MUNICIPALITY,
            {"attributes": {"building_id": 123}},
            {"featureId": 1, "attributes": {"building_id": 123, "stromertrag": 0}},
        ]
    ]
    with patch("data_enricher.requests.get", side_effect=upstream):
        response = client.get(
            "/api/v1/address/profile", query_string={"address": "Example Address 12"}
        )

    assert response.status_code == 200
    assert response.get_json()["live_status"] == "success"


def test_historical_municipality_rows_are_a_genuine_miss(client):
    upstream = [
        Mock(**{"json.return_value": {"results": [row]}})
        for row in [
            _COORDINATES,
            {"attributes": {"is_current_jahr": False, "gde_nr": 4021}},
        ]
    ]
    with patch("data_enricher.requests.get", side_effect=upstream):
        response = client.get(
            "/api/v1/address/profile", query_string={"address": "Example Address 12"}
        )

    assert response.status_code != 503


def test_calculator_units_match_public_responses(client):
    from formation_wizard import calculate_savings_estimate

    spec = client.get("/api/v1/openapi.json").get_json()
    with patch(
        "municipality_profile.db.get_elcom_tariffs",
        return_value=[{"category": "H4", "grid_rp_kwh": 9.5, "total_rp_kwh": 27.5}],
    ):
        response = client.post(
            "/api/v1/leg/value-gap",
            json={
                "bfs_number": 261,
                "num_participants": 20,
                "avg_consumption_kwh": 5000,
            },
        )
    assert response.status_code == 200
    gap = response.get_json()
    assert gap["grid_fee_reduction"] == pytest.approx(3.8)
    assert gap["annual_savings_per_household"] == pytest.approx(
        gap["grid_fee_reduction"] * gap["avg_consumption_kwh"] / 100
    )
    assert gap["total_community_savings"] == pytest.approx(
        gap["annual_savings_per_household"] * gap["num_participants"]
    )

    response = client.post(
        "/api/v1/leg/financial-model",
        json={
            "bfs_number": 261,
            "scenario": {"community_size": 10, "pv_kwp": 30, "consumption_kwh": 4500},
        },
    )
    assert response.status_code == 200
    model = response.get_json()
    estimate = calculate_savings_estimate(4500, 30, 10)
    assert model["assumptions"] == estimate["assumptions"]
    projections = model["projections"]
    assert [row["year"] for row in projections] == list(range(1, 11))
    assert projections[0]["annual_savings_chf"] == estimate["annual_savings_chf"]
    assert (
        model["grid_fee_savings_total_10y"] == projections[-1]["cumulative_savings_chf"]
    )
    assert model["grid_fee_savings_total_10y"] == pytest.approx(
        sum(row["annual_savings_chf"] for row in projections), abs=0.05
    )

    for path, descriptions in {
        "/leg/value-gap": {
            "bfs_number": "BFS municipality identifier.",
            "annual_savings_per_household": "Estimated grid fee savings in CHF per household per year.",
            "total_community_savings": "Estimated grid fee savings in CHF for all participants per year.",
            "grid_fee_reduction": "Grid fee reduction in Rp./kWh for the requested tariff year.",
            "num_participants": "Number of participating households.",
            "avg_consumption_kwh": "Average annual consumption in kWh per household.",
            "assumptions.grid_fee_rp_kwh": "H4 grid fee in Rp./kWh for the requested tariff year.",
            "assumptions.assumed_consumption_kwh": "Typical H4 household consumption in kWh per year.",
        },
        "/leg/financial-model": {
            "bfs_number": "BFS municipality identifier.",
            "projections.items.year": "Projection year, counted from 1 to 10.",
            "projections.items.annual_savings_chf": "Estimated household savings in CHF for this projection year.",
            "projections.items.cumulative_savings_chf": "Estimated household savings in CHF from year 1 through this projection year.",
            "grid_fee_savings_total_10y": "Total projected household savings in CHF over 10 years.",
            "roi_years": "CHF 199 divided by the first year's household savings, in years, rounded to one decimal. Null when those savings are zero or negative. Excludes the cost of the solar installation.",
            "assumptions.community_size": "Number of households in the community.",
            "assumptions.grid_buy_price_rp": "Grid electricity purchase price in Rp./kWh.",
            "assumptions.grid_sell_price_rp": "Grid electricity sale price in Rp./kWh.",
            "assumptions.leg_price_rp": "LEG electricity price in Rp./kWh.",
            "assumptions.solar_kwh_per_kwp": "Annual solar production in kWh per kWp of installed PV capacity.",
        },
    }.items():
        content = spec["paths"][path]["post"]["responses"]["200"]["content"]
        for field, description in descriptions.items():
            schema = content["application/json"]["schema"]
            for part in field.split("."):
                schema = (
                    schema["items"] if part == "items" else schema["properties"][part]
                )
                if "$ref" in schema:
                    name = schema["$ref"].rsplit("/", 1)[-1]
                    schema = spec["components"]["schemas"][name]
            assert schema.get("description") == description, (path, field)


@pytest.mark.parametrize(
    ("annual_savings", "roi_years"),
    [(-10, None), (0, None), (130, 1.5), (3015, 0.1)],
)
def test_roi_years_divides_the_fixed_amount_by_first_year_savings(
    client, annual_savings, roi_years
):
    with patch(
        "formation_wizard.calculate_savings_estimate",
        return_value={"annual_savings_chf": annual_savings, "assumptions": {}},
    ):
        response = client.post("/api/v1/leg/financial-model", json={"bfs_number": 261})

    assert response.status_code == 200
    model = response.get_json()
    assert model["projections"][0]["annual_savings_chf"] == annual_savings
    assert model["roi_years"] == roi_years
