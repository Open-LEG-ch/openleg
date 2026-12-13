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


# Routes and templates that show or change a contact case.
CASE_SOURCES = (
    "admin.py",
    "contact_routes.py",
    "templates/admin/contact_case.html",
    "templates/admin/contact_cases.html",
)


@pytest.mark.parametrize("path", CASE_SOURCES)
def test_no_case_route_or_template_names_a_topic(path):
    import contact_cases

    source = (Path(__file__).parents[1] / path).read_text(encoding="utf-8")
    # Behaviour per topic comes from the registry, never from a topic's name.
    for key in contact_cases.ADMIN_TOPICS:
        assert f"'{key}'" not in source, (path, key)
        assert f'"{key}"' not in source, (path, key)
    assert "WEBSITE_CHANGE" not in source, path


ROOT = Path(__file__).parents[1]


def _calls(path, owner):
    tree = ast.parse((ROOT / path).read_text(encoding="utf-8"))
    return {
        node.func.attr
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == owner
    }


def test_every_source_opens_a_case_through_one_operation():
    for source in ("contact_routes.py", "admin.py"):
        assert "open_case" in _calls(source, "contact_cases")
    creators = {
        str(path.relative_to(ROOT))
        for path in ROOT.glob("*.py")
        if {"create_case", "case_by_nonce"} & _calls(path, "contact_case")
    }
    assert creators == {"contact_cases.py"}
    # Website change reports are parsed and validated there, nothing else.
    assert "from store import" not in (ROOT / "website_changes.py").read_text(
        encoding="utf-8"
    )
