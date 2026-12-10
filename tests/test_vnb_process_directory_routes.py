# SPDX-License-Identifier: AGPL-3.0-or-later
"""The VNB process directory has no public route (#1170).

The route inventory walks the URL map. Every view that reaches the directory
store must be a session-only OpenLEG admin page; no other module may read the
directory at all.
"""

import ast
import inspect
import textwrap
from pathlib import Path

import pytest

from tests.test_i18n import _synthetic_environment

ROOT = Path(__file__).resolve().parents[1]
TOKEN = "synthetic-directory-admin-credential"
# Everything that reads or writes the directory tables.
DIRECTORY_NAMES = {
    name
    for name in (
        "VnbProcessEntryExists",
        "create_vnb_process_entry",
        "update_vnb_process_entry",
        "list_vnb_process_entries",
        "get_vnb_process_entry",
        "record_vnb_process_fact",
        "link_vnb_process_entry",
        "unlink_vnb_process_entry",
    )
}
DIRECTORY_HELPERS = {"_vnb_process_directory_page", "_vnb_process_entry_page"}
EXPECTED_ENDPOINTS = {
    "admin.admin_vnb_process_directory",
    "admin.admin_create_vnb_process_entry",
    "admin.admin_vnb_process_entry",
    "admin.admin_update_vnb_process_entry",
    "admin.admin_record_vnb_process_fact",
    "admin.admin_link_vnb_process_entry",
    "admin.admin_unlink_vnb_process_entry",
}
# Modules allowed to name the directory store or its tables.
OWNERS = {
    "admin.py",
    "database.py",
    "vnb_process_directory.py",
    "store/schema.py",
    "store/schema_migrations.py",
    "store/vnb_process_directory.py",
}


@pytest.fixture
def web(monkeypatch):
    with _synthetic_environment():
        from app import create_app

        application = create_app(
            {
                "TESTING": True,
                "SECRET_KEY": "synthetic-directory-session-key",
                "APP_BASE_URL": "http://localhost",
                "RATELIMIT_STORAGE_URI": "memory://",
            },
            load_environment=False,
            check_database=False,
        )
        monkeypatch.setenv("ADMIN_TOKEN", TOKEN)
        yield application


def _tree(function):
    return ast.parse(textwrap.dedent(inspect.getsource(inspect.unwrap(function))))


def _names(function):
    tree = _tree(function)
    return {
        node.attr if isinstance(node, ast.Attribute) else node.id
        for node in ast.walk(tree)
        if isinstance(node, (ast.Attribute, ast.Name))
    }


def _reads_directory(function):
    return bool(_names(function) & (DIRECTORY_NAMES | DIRECTORY_HELPERS))


def _first_statement(function):
    body = _tree(function).body[0]
    statements = body.body
    if isinstance(statements[0], ast.Expr) and isinstance(
        statements[0].value, ast.Constant
    ):
        statements = statements[1:]
    return ast.unparse(statements[0])


def _directory_rules(web):
    return [
        rule
        for rule in web.url_map.iter_rules()
        if _reads_directory(web.view_functions[rule.endpoint])
    ]


def _path(rule):
    return rule.rule.replace("<int:entry_id>", "1")


def test_route_inventory_finds_only_the_admin_directory_pages(web):
    rules = _directory_rules(web)
    assert {rule.endpoint for rule in rules} == EXPECTED_ENDPOINTS
    for rule in rules:
        assert rule.rule.startswith("/admin/vnb-process-directory")


def test_every_directory_route_requires_an_admin_session_first(web):
    import admin

    for rule in _directory_rules(web):
        view = web.view_functions[rule.endpoint]
        assert _first_statement(view) == "require_admin(session_only=True)"
        assert rule.endpoint in admin._ADMIN_BROWSER_ENDPOINTS


@pytest.mark.parametrize(
    "headers",
    [{}, {"X-Admin-Token": TOKEN}, {"X-Admin-Token": "wrong"}],
    ids=["anonymous", "admin-token-without-session", "wrong-token"],
)
def test_directory_routes_refuse_requests_without_an_admin_session(
    web, headers, monkeypatch
):
    import database

    def unreachable(*_args, **_kwargs):
        raise AssertionError("the directory store was reached")

    for name in DIRECTORY_NAMES - {"VnbProcessEntryExists"}:
        monkeypatch.setattr(database, name, unreachable)
    client = web.test_client()
    for rule in _directory_rules(web):
        for method in rule.methods - {"HEAD", "OPTIONS"}:
            response = client.open(_path(rule), method=method, headers=headers)
            assert response.status_code == 403, (rule.rule, method)


def test_directory_routes_do_not_exist_without_an_admin_credential(web, monkeypatch):
    monkeypatch.delenv("ADMIN_TOKEN")
    client = web.test_client()
    for rule in _directory_rules(web):
        for method in rule.methods - {"HEAD", "OPTIONS"}:
            assert client.open(_path(rule), method=method).status_code == 404


def test_no_other_module_names_the_directory():
    sources = [
        path
        for pattern in ("*.py", "store/*.py", "mcp_sidecar/**/*.py")
        for path in ROOT.glob(pattern)
    ]
    readers = {
        str(path.relative_to(ROOT))
        for path in sources
        if "vnb_process" in path.read_text(encoding="utf-8")
    }
    assert readers == OWNERS
    templates = {
        str(path.relative_to(ROOT / "templates"))
        for path in (ROOT / "templates").rglob("*")
        if path.is_file() and "vnb_process" in path.read_text(encoding="utf-8")
    }
    assert templates == {
        "admin/ops.html",
        "admin/vnb_process_directory.html",
        "admin/vnb_process_entry.html",
    }
