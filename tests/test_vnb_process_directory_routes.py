# SPDX-License-Identifier: AGPL-3.0-or-later
"""The VNB process directory has no public route (#1170, #1174, #1175).

The route inventory walks the URL map. Every view that reaches the directory
store must be a session-only OpenLEG admin page: a directory page, or a
contact case page, which lists the entries a case can be applied to. The
website change module may check that an entry exists, so its internal endpoint
reaches no directory read itself.
The one other exception is the
formation view of the LEG workspace, which reads the linked entry of the
viewer's own LEG through a single store read; no other module may read the
directory at all.
"""

import ast
import inspect
import re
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
        "get_linked_vnb_process_facts",
        "VnbProcessSourceCaseMissing",
        "list_vnb_process_facts_citing_case",
        "vnb_process_entry_exists",
    )
}
# The website change module may ask whether an entry exists and nothing else;
# test_the_website_monitor_only_checks_that_an_entry_exists.
EXISTENCE_CHECK = "vnb_process_entry_exists"
INTERNAL_EXISTENCE_ENDPOINTS = {"admin.api_internal_website_change"}
# The formation view's only read and the one function that calls it.
FORMATION_READ = "get_linked_vnb_process_facts"
FORMATION_HELPER = "_formation_vnb_process"
DIRECTORY_HELPERS = {
    "_vnb_process_directory_page",
    "_vnb_process_entry_page",
    "_contact_case_page",
}
# Contact case pages check the admin session in this helper before anything
# else; test_the_contact_case_guard_checks_the_admin_session_first pins that.
CONTACT_CASE_GUARD = "_require_contact_case_admin()"
EXPECTED_ENDPOINTS = {
    "admin.admin_vnb_process_directory",
    "admin.admin_create_vnb_process_entry",
    "admin.admin_vnb_process_entry",
    "admin.admin_update_vnb_process_entry",
    "admin.admin_record_vnb_process_fact",
    "admin.admin_link_vnb_process_entry",
    "admin.admin_unlink_vnb_process_entry",
    "admin.admin_contact_case",
    "admin.admin_insert_contact_case_template",
    "admin.admin_reply_contact_case",
    "admin.admin_resend_contact_case_confirmation",
    "admin.admin_apply_contact_case_fact",
    "admin.admin_close_contact_case",
}
# Modules allowed to name the directory store or its tables.
_DIRECTORY_IDENTIFIER = re.compile(r"vnb_process_|_vnb_process")
OWNERS = {
    "admin.py",
    "dashboard.py",
    "database.py",
    "vnb_process_directory.py",
    "store/schema.py",
    "store/schema_migrations.py",
    "store/vnb_process_directory.py",
    # The retention purge asks which cases a fact cites.
    "store/contact_case.py",
}
# Modules that may name only these directory identifiers. A website change
# report may name an entry that must exist.
LIMITED_OWNERS = {"website_changes.py": {EXISTENCE_CHECK}}
_DIRECTORY_WORD = re.compile(r"\w*(?:vnb_process_|_vnb_process)\w*")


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
        if rule.endpoint not in INTERNAL_EXISTENCE_ENDPOINTS
        and _reads_directory(web.view_functions[rule.endpoint])
    ]


def _path(rule):
    return rule.rule.replace("<int:entry_id>", "1").replace("<int:case_id>", "1")


def test_route_inventory_finds_only_the_admin_directory_pages(web):
    rules = _directory_rules(web)
    assert {rule.endpoint for rule in rules} == EXPECTED_ENDPOINTS
    for rule in rules:
        assert rule.rule.startswith(
            ("/admin/vnb-process-directory", "/admin/contact-cases/")
        )


def test_every_directory_route_requires_an_admin_session_first(web):
    import admin

    for rule in _directory_rules(web):
        view = web.view_functions[rule.endpoint]
        assert _first_statement(view) in {
            "require_admin(session_only=True)",
            CONTACT_CASE_GUARD,
        }
        assert rule.endpoint in admin._ADMIN_BROWSER_ENDPOINTS


def test_the_website_monitor_only_checks_that_an_entry_exists(web):
    for endpoint in INTERNAL_EXISTENCE_ENDPOINTS:
        view = web.view_functions[endpoint]
        assert _first_statement(view) == "require_internal_token()"
        assert not _names(view) & (DIRECTORY_NAMES | DIRECTORY_HELPERS)
    import website_changes

    module_names = {
        node.attr if isinstance(node, ast.Attribute) else node.id
        for node in ast.walk(ast.parse(inspect.getsource(website_changes)))
        if isinstance(node, (ast.Attribute, ast.Name))
    }
    assert module_names & (DIRECTORY_NAMES | DIRECTORY_HELPERS) == {EXISTENCE_CHECK}
    client = web.test_client()
    for headers in ({}, {"X-Internal-Token": "wrong"}):
        response = client.post("/api/internal/website-changes", headers=headers)
        assert response.status_code == 403


def test_the_contact_case_guard_checks_the_admin_session_first():
    import admin

    guard = admin._require_contact_case_admin
    assert _first_statement(guard) == "require_admin(session_only=True)"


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
    # Directory identifiers carry "vnb_process_" or "_vnb_process". The contact
    # form's "vnb_process" topic key is a topic, not a directory read.
    readers = {
        str(path.relative_to(ROOT))
        for path in sources
        if _DIRECTORY_IDENTIFIER.search(path.read_text(encoding="utf-8"))
    }
    assert readers == OWNERS | set(LIMITED_OWNERS)
    for path, allowed in LIMITED_OWNERS.items():
        words = _DIRECTORY_WORD.findall((ROOT / path).read_text(encoding="utf-8"))
        assert set(words) == allowed, path
    templates = {
        str(path.relative_to(ROOT / "templates"))
        for path in (ROOT / "templates").rglob("*")
        if path.is_file() and "vnb_process" in path.read_text(encoding="utf-8")
    }
    assert templates == {
        "leg_workspace/formation.html",
        "admin/ops.html",
        "admin/vnb_process_directory.html",
        "admin/vnb_process_entry.html",
        "admin/contact_case.html",
        "admin/contact_cases.html",
    }


def _functions(path):
    """Every function in one module with the names its body uses."""
    tree = ast.parse((ROOT / path).read_text(encoding="utf-8"))
    return {
        node.name: {
            child.attr if isinstance(child, ast.Attribute) else child.id
            for child in ast.walk(node)
            if isinstance(child, (ast.Attribute, ast.Name))
        }
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }


def test_only_the_admin_formation_view_reads_the_linked_entry():
    functions = _functions("dashboard.py")
    assert {name for name, used in functions.items() if FORMATION_READ in used} == {
        FORMATION_HELPER
    }
    assert {name for name, used in functions.items() if FORMATION_HELPER in used} == {
        "leg_overview"
    }
    # Which viewers and pages reach the read is checked by request in
    # test_only_the_leg_admin_overview_reads_the_directory.
    readers = {
        str(path.relative_to(ROOT))
        for pattern in ("*.py", "store/*.py", "mcp_sidecar/**/*.py")
        for path in ROOT.glob(pattern)
        if FORMATION_READ in path.read_text(encoding="utf-8")
        or "current_facts_for_community" in path.read_text(encoding="utf-8")
    }
    assert readers == {"dashboard.py", "database.py", "store/vnb_process_directory.py"}


def _reaches_leg_overview(functions):
    reaching = {"leg_overview"}
    while True:
        more = {name for name, used in functions.items() if used & reaching}
        if more <= reaching:
            return reaching - {"leg_overview"}
        reaching |= more


# Workspace routes that render the LEG workspace through leg_overview, which
# checks the viewer's membership before the formation view reads anything.
# A new route here must be added on purpose.
FORMATION_VIEW_ENDPOINTS = {
    "main.leg_community_activate",
    "main.leg_community_battery",
    "main.leg_community_correspondence",
    "main.leg_community_invite",
    "main.leg_community_member_roles",
    "main.leg_community_start_confirmation",
    "main.leg_dashboard",
    "main.leg_workspace_page",
}


def test_every_other_route_is_directory_free(web):
    reaching = _reaches_leg_overview(_functions("dashboard_routes.py"))
    formation_routes = set()
    for rule in web.url_map.iter_rules():
        view = inspect.unwrap(web.view_functions[rule.endpoint])
        names = _names(view)
        if rule.endpoint in EXPECTED_ENDPOINTS | INTERNAL_EXISTENCE_ENDPOINTS:
            continue
        assert not names & (DIRECTORY_NAMES | DIRECTORY_HELPERS | {FORMATION_HELPER})
        if view.__module__ == "dashboard_routes" and (
            view.__name__ in reaching or "leg_overview" in names
        ):
            formation_routes.add(rule.endpoint)
    assert formation_routes == FORMATION_VIEW_ENDPOINTS
