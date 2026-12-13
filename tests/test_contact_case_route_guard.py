# SPDX-License-Identifier: AGPL-3.0-or-later
"""Admin routes change a contact case only through the contact case module."""

import ast
import subprocess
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
CASE_STORE_WRITERS = {"create_case", "case_by_nonce"}


def _tree(path):
    return ast.parse((ROOT / path).read_text(encoding="utf-8"))


def _function(path, name):
    (function,) = (
        node
        for node in ast.walk(_tree(path))
        if isinstance(node, ast.FunctionDef) and node.name == name
    )
    return function


def _own_nodes(function):
    """The nodes the function runs itself.

    Functions defined inside it are skipped, and so is a generator
    expression's lazy part: only its first iterable runs right away.
    """
    pending = list(function.body)
    while pending:
        node = pending.pop()
        if isinstance(
            node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)
        ):
            continue
        if isinstance(node, ast.GeneratorExp):
            pending.append(node.generators[0].iter)
            continue
        yield node
        pending.extend(ast.iter_child_nodes(node))


def _calls_open_case(function):
    return any(
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "open_case"
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "contact_cases"
        for node in _own_nodes(function)
    )


def _names(tree):
    return {
        node.attr if isinstance(node, ast.Attribute) else node.id
        for node in ast.walk(tree)
        if isinstance(node, (ast.Attribute, ast.Name))
    } | {
        alias.name.rsplit(".", 1)[-1]
        for node in ast.walk(tree)
        if isinstance(node, (ast.Import, ast.ImportFrom))
        for alias in node.names
    }


@pytest.mark.parametrize(
    ("path", "endpoint"),
    [
        ("contact_routes.py", "topic_form"),
        ("admin.py", "api_internal_website_change"),
    ],
)
def test_every_source_opens_a_case_through_one_operation(path, endpoint):
    assert _calls_open_case(_function(path, endpoint))


def test_only_the_contact_case_module_opens_a_case_in_storage():
    # Every tracked or new application module at any depth, as git sees it,
    # so ignored copies (mutants/, virtualenvs, scratch) don't count.
    listed = subprocess.check_output(
        ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"]
        + ["--", "*.py"],
        cwd=ROOT,
    ).decode()
    sources = [
        ROOT / name
        for name in set(listed.split("\0")) - {""}
        if not {"tests", "mutants", "scratch", "work"} & set(Path(name).parts)
        and (ROOT / name).is_file()
    ]
    openers = {
        str(path.relative_to(ROOT))
        for path in sources
        if CASE_STORE_WRITERS & _names(_tree(path.relative_to(ROOT)))
    }
    # store/contact_case.py defines them; it names neither otherwise.
    assert openers == {"contact_cases.py"}


def test_website_changes_reads_no_case_storage():
    # Website change reports are parsed and validated there, nothing else.
    imported = {
        node.module if isinstance(node, ast.ImportFrom) else alias.name
        for node in ast.walk(_tree("website_changes.py"))
        if isinstance(node, (ast.Import, ast.ImportFrom))
        for alias in node.names
    }
    assert not {name for name in imported if name and name.startswith("store")}
