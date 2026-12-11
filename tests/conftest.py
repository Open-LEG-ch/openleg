# SPDX-License-Identifier: AGPL-3.0-or-later
"""Pytest fixtures and mock data for OpenLEG tests."""

import os
import re
import sys
from unittest.mock import MagicMock, patch

import pytest

# Ensure project root is on path
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# Imported after the path setup, so --import-mode=importlib finds scripts.
from scripts.shard_durations import (
    JUNIT_NODE_ID_PROPERTY,
    DurationsFileError,
    assign_shards,
    load_durations,
)

# Mock database before importing app
os.environ.setdefault("DATABASE_URL", "")
os.environ.setdefault("ADMIN_TOKEN", "test-admin-token")
os.environ.setdefault("CRON_SECRET", "test-cron-secret")


# === Test sharding ===


def pytest_addoption(parser):
    parser.addoption(
        "--shard",
        metavar="INDEX/COUNT",
        help=(
            "Run shard INDEX of COUNT (1-based). Shards balance the seconds"
            " recorded in tests/shard_durations.json."
        ),
    )


_SHARD = pytest.StashKey[tuple[int, int, dict[str, float]]]()


def pytest_configure(config):
    value = config.getoption("--shard")
    if value is None:
        return
    match = re.fullmatch(r"([0-9]+)/([0-9]+)", value)
    if match is None:
        raise pytest.UsageError(f"--shard expects INDEX/COUNT, not {value!r}")
    index, count = int(match[1]), int(match[2])
    if not 1 <= index <= count:
        raise pytest.UsageError(f"--shard needs 1 <= INDEX <= COUNT, not {value!r}")
    try:
        durations = load_durations()
    except DurationsFileError as error:
        raise pytest.UsageError(f"--shard: {error}") from None
    config.stash[_SHARD] = index, count, durations


# The outermost wrapper resumes after every other implementation, so each
# shard splits the same final selection and keeps its part in that order.
@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_collection_modifyitems(config, items):
    """Keep this shard's tests after every other hook has selected and sorted."""
    result = yield
    if _SHARD in config.stash:
        index, count, durations = config.stash[_SHARD]
        shards = assign_shards([item.nodeid for item in items], durations, count)
        selected = [
            item
            for item, shard in zip(items, shards, strict=True)
            if shard == index - 1
        ]
        kept = {id(item) for item in selected}
        config.hook.pytest_deselected(
            items=[item for item in items if id(item) not in kept]
        )
        items[:] = selected
    if config.getoption("xmlpath", None):
        # JUnit XML keeps only a dotted classname and a name, which do not map
        # back to a node ID reliably. scripts/update_test_durations.py reads
        # this property instead.
        for item in items:
            item.user_properties.append((JUNIT_NODE_ID_PROPERTY, item.nodeid))
    return result


# === Process-wide registries ===


@pytest.fixture(autouse=True)
def _restore_vnb_adapters():
    """Undo VNB adapters a test installs, so later tests see the real registry.

    Tests that start sandbox_worker.py in-process run sandbox_formation.install,
    which replaces the manual handover with a delivering simulation for the rest
    of the process. Collection imports vnb_exchange in a full or sharded run.
    """
    module = sys.modules.get("vnb_exchange")
    saved = dict(module.ADAPTERS) if module is not None else None
    yield
    if saved is not None:
        module.ADAPTERS.clear()
        module.ADAPTERS.update(saved)


@pytest.fixture(autouse=True)
def _restore_limiter_storage_state():
    """Undo a dead-storage mark a test leaves on the shared rate limiter.

    Flask-Limiter marks its storage dead when a backend fails, for example the
    fail-open tests' unreachable Redis, and clears the mark only after a timed
    recovery check. A later test would then switch from the fallback store to
    the primary one partway through and lose the counts it had made.
    """
    module = sys.modules.get("security_extensions")
    saved = module.limiter._storage_dead if module is not None else False
    yield
    module = sys.modules.get("security_extensions")
    if module is not None:
        module.limiter._storage_dead = saved


# === Mock Data ===

MOCK_ELCOM_TARIFFS = [
    {
        "bfs_number": 261,
        "year": 2026,
        "operator_name": "EKZ",
        "category": "H4",
        "total_rp_kwh": 27.5,
        "energy_rp_kwh": 12.0,
        "grid_rp_kwh": 9.5,
        "municipality_fee_rp_kwh": 3.0,
        "kev_rp_kwh": 3.0,
    },
    {
        "bfs_number": 261,
        "year": 2026,
        "operator_name": "EKZ",
        "category": "H1",
        "total_rp_kwh": 32.0,
        "energy_rp_kwh": 14.0,
        "grid_rp_kwh": 11.0,
        "municipality_fee_rp_kwh": 4.0,
        "kev_rp_kwh": 3.0,
    },
]

MOCK_MUNICIPALITY_PROFILE = {
    "bfs_number": 261,
    "name": "Dietikon",
    "kanton": "ZH",
    "population": 29000,
    "solar_potential_pct": 45.0,
    "solar_installed_kwp": 15000.0,
    "ev_share_pct": 12.0,
    "renewable_heating_pct": 35.0,
    "electricity_consumption_mwh": 180000.0,
    "renewable_production_mwh": 25000.0,
    "leg_value_gap_chf": 171.0,
    "energy_transition_score": 42.5,
    "data_sources": {"elcom": True, "energie_reporter": True},
}

MOCK_SONNENDACH = {
    "bfs_number": 261,
    "total_roof_area_m2": 500000.0,
    "suitable_roof_area_m2": 250000.0,
    "potential_kwh_year": 200000000.0,
    "potential_kwp": 180000.0,
    "utilization_pct": 8.3,
}

MOCK_PROFILES_LIST = [
    MOCK_MUNICIPALITY_PROFILE,
    {
        "bfs_number": 247,
        "name": "Schlieren",
        "kanton": "ZH",
        "population": 20000,
        "solar_potential_pct": 40.0,
        "solar_installed_kwp": 8000.0,
        "ev_share_pct": 10.0,
        "renewable_heating_pct": 30.0,
        "electricity_consumption_mwh": 120000.0,
        "renewable_production_mwh": 15000.0,
        "leg_value_gap_chf": 155.0,
        "energy_transition_score": 38.0,
        "data_sources": {},
    },
]


# === Fixtures ===


@pytest.fixture
def municipality_profile_with_solar(monkeypatch):
    """Provide a municipality profile that renders the public solar chart."""
    import database
    import municipality_profile

    monkeypatch.setattr(database, "get_interest_count", lambda *args, **kwargs: 0)
    monkeypatch.setattr(
        municipality_profile,
        "profile_context",
        lambda *args, **kwargs: {
            "profile": {"bfs_number": 261, "name": "Synthetic", "kanton": "ZH"},
            "solar": {
                "suitable_roof_area_m2": 250000,
                "total_roof_area_m2": 500000,
                "potential_kwp": 180000,
                "utilization_pct": 8.3,
            },
            "solar_score": None,
            "jsonld": {},
        },
    )


@pytest.fixture
def mock_db():
    """Mock database module."""
    with patch.dict("sys.modules", {"database": MagicMock()}):
        import database as db

        db.is_db_available = MagicMock(return_value=True)
        db.get_elcom_tariffs = MagicMock(return_value=MOCK_ELCOM_TARIFFS)
        db.save_elcom_tariffs = MagicMock(return_value=2)
        db.get_municipality_profile = MagicMock(return_value=MOCK_MUNICIPALITY_PROFILE)
        db.get_all_municipality_profiles = MagicMock(return_value=MOCK_PROFILES_LIST)
        db.save_municipality_profile = MagicMock(return_value=True)
        db.get_sonnendach_municipal = MagicMock(return_value=MOCK_SONNENDACH)
        db.save_sonnendach_municipal = MagicMock(return_value=True)
        yield db


@pytest.fixture
def app(mock_db):
    """Flask test app with mocked dependencies."""
    with (
        patch("database.is_db_available", return_value=True),
        patch("database.init_db", return_value=True),
        patch("database.get_stats", return_value={"total_buildings": 0}),
        patch("database.seed_default_tenant", return_value=True),
    ):
        # Import after mocking
        from flask import Flask

        from api_public import public_api_bp
        from health import health_bp
        from i18n import init_app as init_i18n

        test_app = Flask(
            __name__,
            template_folder=os.path.join(
                os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "templates"
            ),
        )
        test_app.config.update(TESTING=True, SECRET_KEY="i18n-test-session")
        init_i18n(test_app)
        test_app.register_blueprint(public_api_bp)
        test_app.register_blueprint(health_bp)
        yield test_app


@pytest.fixture
def client(app):
    """Flask test client."""
    return app.test_client()


@pytest.fixture
def validate_public_api_responses(app):
    """Validate actual HTTP responses in the existing public API scenarios."""
    import json
    import re
    from pathlib import Path

    from flask import request
    from jsonschema import Draft202012Validator
    from referencing import Registry, Resource

    spec = json.loads(
        (
            Path(__file__).resolve().parents[1] / "docs/openapi/public-v1.json"
        ).read_text()
    )
    registry = Registry().with_resource(
        "urn:openleg:public-v1",
        Resource.from_contents(
            {"$schema": "https://json-schema.org/draft/2020-12/schema", **spec}
        ),
    )

    @app.after_request
    def validate_response(response):
        if request.url_rule is None or request.url_rule.rule == "/api/v1/docs":
            return response
        path = re.sub(
            r"<(?:[^:<>]+:)?([^<>]+)>", r"{\1}", request.url_rule.rule
        ).removeprefix("/api/v1")
        assert response.is_json
        # Keep local component references anchored to the complete document.
        validator = Draft202012Validator(
            {
                "$ref": "urn:openleg:public-v1#/paths/"
                + path.replace("~", "~0").replace("/", "~1")
                + "/"
                + request.method.lower()
                + "/responses/"
                + str(response.status_code)
                + "/content/application~1json/schema"
            },
            registry=registry,
        )
        validator.validate(response.get_json())
        return response
