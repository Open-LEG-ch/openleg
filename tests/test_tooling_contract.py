# SPDX-License-Identifier: AGPL-3.0-or-later
"""Contracts for development tooling upgrades."""

import tomllib
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _locked_pins(filename):
    return {
        line.split()[0]
        for line in (PROJECT_ROOT / filename).read_text().splitlines()
        if line and line[0].isalnum()
    }


def test_ruff_017_is_pinned_with_reviewed_exceptions():
    config = tomllib.loads((PROJECT_ROOT / "pyproject.toml").read_text())
    requirements = _locked_pins("requirements-dev.txt")
    runtime_requirements = _locked_pins("requirements.txt")

    assert "ruff==0.17.6" in requirements
    assert "tzdata==2026.6" in runtime_requirements
    # Catalogs and MO bytes are built with this Babel; 2.19 changes fr/it plurals.
    assert "babel==2.18.0" in runtime_requirements
    assert config["tool"]["ruff"]["lint"]["ignore"] == ["BLE001", "SIM117"]
