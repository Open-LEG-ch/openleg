# SPDX-License-Identifier: AGPL-3.0-or-later
"""Admin routes change a contact case only through the contact case module."""

import ast
from pathlib import Path

import pytest

pytestmark = pytest.mark.contract

# Storage names the admin routes may use: reads and the storage error.
ADMIN_STORE_READS = {
    "ContactCaseStoreError",
    "STATUSES",
    "count_cases",
    "get_case",
    "list_cases",
    "list_events",
    "list_messages",
}


def test_admin_routes_change_a_case_only_through_the_module():
    source = (Path(__file__).parents[1] / "admin.py").read_text(encoding="utf-8")
    used = {
        node.attr
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Attribute)
        and isinstance(node.value, ast.Name)
        and node.value.id == "contact_case"
    }
    assert used
    assert used <= ADMIN_STORE_READS
