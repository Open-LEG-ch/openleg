# SPDX-License-Identifier: AGPL-3.0-or-later
"""The scheduled-job surface lives apart from the product routes.

app.py mixed four jobs: product routes, the neighbour helpers, the cron
endpoints, and the application factory. No product request ever reaches a cron
route, and the operator surface was split off the same way in #271.
"""

import ast
import hmac
from pathlib import Path
from unittest.mock import patch

import pytest

import app as app_module
from store import invoice_query

ROOT = Path(__file__).resolve().parents[1]

CRON_RULES = {
    "/api/cron/process-emails",
    "/api/cron/cleanup-interest",
    "/api/cron/purge-contact-cases",
    "/api/cron/cleanup-telemetry",
    "/api/cron/refresh-public-data",
    "/api/cron/backfill-elcom",
    "/api/cron/process-billing",
    "/api/cron/process-operator-webhooks",
    "/api/cron/verify-registry-entries",
    "/api/cron/import-sdat",
    "/api/cron/invoice-query-reminders",
}

SKIP_DIRS = {
    ".git",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    ".venv",
    ".worktrees",
    "__pycache__",
    "archive",
    "mutants",
    "node_modules",
    "private",
    "scripts",
    "tests",
}


def _product_modules():
    for path in ROOT.rglob("*.py"):
        if SKIP_DIRS.intersection(path.relative_to(ROOT).parts):
            continue
        yield path


@pytest.fixture
def application():
    app = app_module.create_app(
        {
            "TESTING": True,
            "RATELIMIT_STORAGE_URI": "memory://",
            "APP_BASE_URL": "http://localhost",
        },
        load_environment=False,
        check_database=False,
    )
    app.config["CRON_SECRET"] = "test-secret"
    return app


def test_every_cron_route_still_answers_at_the_same_url(application):
    registered = {str(rule) for rule in application.url_map.iter_rules()}

    assert CRON_RULES <= registered


def test_operator_webhook_cron_uses_an_explicit_bounded_batch(application):
    with patch("cron.operator_api.dispatch_pending_webhooks") as dispatch:
        dispatch.return_value = {"attempted": 0, "delivered": 0, "failed": 0}
        response = application.test_client().post(
            "/api/cron/process-operator-webhooks",
            headers={"X-Cron-Secret": application.config["CRON_SECRET"]},
        )

    assert response.status_code == 200
    dispatch.assert_called_once_with(max_attempts=5, batch_size=50)


def test_every_cron_route_is_served_by_the_cron_blueprint(application):
    owners = {
        str(rule): rule.endpoint.split(".")[0]
        for rule in application.url_map.iter_rules()
        if str(rule) in CRON_RULES
    }

    assert owners == dict.fromkeys(CRON_RULES, "cron")


def test_every_route_on_the_blueprint_requires_the_cron_secret():
    """The blueprint's whole point. An admin-guarded route does not belong here."""
    source = (ROOT / "cron.py").read_text(encoding="utf-8")
    tree = ast.parse(source, filename="cron.py")

    guarded = {}
    for node in tree.body:
        if not isinstance(node, ast.FunctionDef) or node.name.startswith("_"):
            continue
        calls = {
            child.func.id
            for child in ast.walk(node)
            if isinstance(child, ast.Call) and isinstance(child.func, ast.Name)
        }
        guarded[node.name] = "_require_cron_secret" in calls

    assert guarded and all(guarded.values()), guarded


def test_the_email_queue_read_sits_with_the_other_operator_routes():
    """It answers to an admin token, not to the cron secret."""
    admin_source = (ROOT / "admin.py").read_text(encoding="utf-8")

    assert "/api/email/stats" in admin_source
    assert "/api/email/stats" not in (ROOT / "cron.py").read_text(encoding="utf-8")


def test_the_cron_secret_guard_has_one_home():
    """Two copies of a fail-closed guard is one copy that stops being updated."""
    homes = []
    for path in _product_modules():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in tree.body:
            if (
                isinstance(node, ast.FunctionDef)
                and node.name == "_require_cron_secret"
            ):
                homes.append(path.name)

    assert homes == ["cron.py"]


def test_app_no_longer_defines_cron_routes():
    source = (ROOT / "app.py").read_text(encoding="utf-8")

    assert "/api/cron/" not in source
    assert "_require_cron_secret" not in source


def test_invoice_query_reminders_fails_closed_without_the_secret(application):
    response = application.test_client().post("/api/cron/invoice-query-reminders")

    assert response.status_code == 403


def test_invoice_query_reminders_marks_each_due_case(application, monkeypatch):
    monkeypatch.setattr(
        invoice_query,
        "due_invoice_query_reminders",
        lambda now: [{"id": 7}, {"id": 9}],
    )
    marked = []

    def fake_mark(case_id, actor):
        marked.append((case_id, actor))
        return True

    monkeypatch.setattr(invoice_query, "mark_invoice_query_reminded", fake_mark)

    response = application.test_client().post(
        "/api/cron/invoice-query-reminders",
        headers={"X-Cron-Secret": "test-secret"},
    )

    assert response.status_code == 200
    assert response.get_json() == {"reminded": 2}
    assert marked == [(7, "system"), (9, "system")]


def test_cron_secret_in_the_query_string_is_refused(application):
    """Query strings land in access logs, so the secret only counts as a header."""
    secret = application.config["CRON_SECRET"]
    with patch("cron.operator_api.dispatch_pending_webhooks") as dispatch:
        response = application.test_client().post(
            f"/api/cron/process-operator-webhooks?secret={secret}"
        )

    assert response.status_code == 403
    dispatch.assert_not_called()


@pytest.mark.parametrize("supplied", ["", "wrong", "test-secre", "test-secretX"])
def test_a_wrong_cron_secret_header_is_refused(application, supplied):
    with patch("cron.operator_api.dispatch_pending_webhooks") as dispatch:
        response = application.test_client().post(
            "/api/cron/process-operator-webhooks",
            headers={"X-Cron-Secret": supplied},
        )

    assert response.status_code == 403
    dispatch.assert_not_called()


def test_cron_secret_comparison_is_constant_time(application):
    with (
        patch("cron.hmac.compare_digest", wraps=hmac.compare_digest) as cmp,
        patch("cron.operator_api.dispatch_pending_webhooks") as dispatch,
    ):
        dispatch.return_value = {"attempted": 0, "delivered": 0, "failed": 0}
        response = application.test_client().post(
            "/api/cron/process-operator-webhooks",
            headers={"X-Cron-Secret": application.config["CRON_SECRET"]},
        )

    assert response.status_code == 200
    cmp.assert_called_once()
