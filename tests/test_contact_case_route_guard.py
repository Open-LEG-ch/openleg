# SPDX-License-Identifier: AGPL-3.0-or-later
"""Admin routes change a contact case only through the contact case module."""

import ast
from pathlib import Path

import pytest
from flask import Flask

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


@pytest.mark.parametrize(
    ("answers", "expected"),
    [
        ("7", 7),
        ("9223372036854775807", 2**63 - 1),
        ("9223372036854775808", None),
        ("99999999999999999999", None),
        ("", None),
        ("\u00b2", None),
    ],
)
def test_the_last_seen_message_accepts_every_log_id(answers, expected):
    import admin

    with Flask(__name__).test_request_context(method="POST", data={"answers": answers}):
        assert admin._answered_message_id() == expected
