# SPDX-License-Identifier: AGPL-3.0-or-later
"""Tests for private ops dashboard and internal snapshot ingestion."""

import json
import os
from unittest.mock import MagicMock, patch

import pytest

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@pytest.fixture(autouse=True)
def _pin_test_environment(monkeypatch):
    monkeypatch.setenv("REDIS_URL", "memory://")
    monkeypatch.setenv("APP_BASE_URL", "http://localhost:5003")
    monkeypatch.setenv("AGENTMAIL_WEBHOOK_SECRET", "")


class TestAdminOpsRoutes:
    def test_admin_ops_requires_admin(self):
        with (
            patch.dict(
                os.environ,
                {
                    "DATABASE_URL": "postgresql://x:x@localhost/x",
                    "ADMIN_TOKEN": "test123",
                    "INTERNAL_TOKEN": "secret-internal",
                },
            ),
            patch("database.init_db", return_value=True),
            patch("database._connection_pool", MagicMock()),
            patch("database.is_db_available", return_value=True),
        ):
            from app import create_app

            app = create_app(load_environment=False)

            client = app.test_client()
            resp = client.get("/admin/ops")
            assert resp.status_code == 403

    def test_admin_ops_returns_json(self):
        snapshots = [
            {
                "id": 1,
                "source": "openclaw",
                "category": "openclaw_health",
                "status": "ok",
                "summary_text": "Gateway healthy",
                "payload": {"sessions": 1},
                "created_at": "2026-06-14T10:00:00",
            },
            {
                "id": 2,
                "source": "agentmail",
                "category": "lea_inbox",
                "status": "received",
                "summary_text": "New LEA inbox item",
                "payload": {"subject": "Hello"},
                "created_at": "2026-06-14T10:05:00",
            },
        ]
        with (
            patch.dict(
                os.environ,
                {
                    "DATABASE_URL": "postgresql://x:x@localhost/x",
                    "ADMIN_TOKEN": "test123",
                    "INTERNAL_TOKEN": "secret-internal",
                },
            ),
            patch("database.init_db", return_value=True),
            patch("database._connection_pool", MagicMock()),
            patch("database.is_db_available", return_value=True),
            patch("database.get_ops_snapshots", return_value=snapshots),
            patch("database.get_lea_reports", return_value=[]),
        ):
            from app import create_app

            app = create_app(load_environment=False)

            client = app.test_client()
            resp = client.get(
                "/admin/ops",
                headers={"X-Admin-Token": "test123"},
            )
            assert resp.status_code == 200
            data = json.loads(resp.data)
            assert "latest" in data
            assert "counts" in data
            assert data["counts"]["lea_inbox"] == 1

    def test_admin_ops_exposes_interest_intake_to_operator(self):
        interest = [
            {
                "email": "riedholz@example.ch",
                "municipality_name": "Riedholz",
                "bfs_number": 2554,
                "verified": True,
                "source": "coverage_request",
            }
        ]
        with (
            patch.dict(
                os.environ,
                {
                    "DATABASE_URL": "postgresql://x:x@localhost/x",
                    "ADMIN_TOKEN": "test123",
                    "INTERNAL_TOKEN": "secret-internal",
                },
            ),
            patch("database.init_db", return_value=True),
            patch("database._connection_pool", MagicMock()),
            patch("database.is_db_available", return_value=True),
            patch("database.get_ops_snapshots", return_value=[]),
            patch("database.get_lea_reports", return_value=[]),
            patch("database.list_registry_entries", return_value=[]),
            patch("database.get_registry_pending_count", return_value=0),
            patch(
                "database.get_registry_entries_needing_verification", return_value=[]
            ),
            patch("database.get_operator_interest_records", return_value=interest),
            patch(
                "database.get_operator_interest_counts",
                return_value={
                    "interest_verified": 1,
                    "interest_unverified": 0,
                },
            ),
        ):
            from app import create_app

            app = create_app(load_environment=False)
            response = app.test_client().get(
                "/admin/ops", headers={"X-Admin-Token": "test123"}
            )

        data = response.get_json()
        assert data["interest_records"] == interest
        assert data["counts"]["interest_verified"] == 1
        assert data["counts"]["interest_unverified"] == 0

    @pytest.mark.parametrize("fails", [False, True])
    def test_admin_ops_surfaces_sdat_reply_states(self, fails):
        summary = {
            "counts": {
                "pending": 1,
                "publishing": 0,
                "sent": 2,
                "failed": 1,
                "manual": 0,
                "overdue": 1,
                "needs_attention": 1,
            },
            "overdue": [{"id": 3, "kind": "313", "state": "failed"}],
            "needs_attention": [{"id": 4, "kind": "313", "state": "publishing"}],
        }
        reader = (
            {"side_effect": RuntimeError("down")}
            if fails
            else {"return_value": summary}
        )
        with (
            patch.dict(
                os.environ,
                {
                    "DATABASE_URL": "postgresql://x:x@localhost/x",
                    "ADMIN_TOKEN": "test123",
                    "INTERNAL_TOKEN": "secret-internal",
                },
            ),
            patch("database.init_db", return_value=True),
            patch("database._connection_pool", MagicMock()),
            patch("database.is_db_available", return_value=True),
            patch("database.get_ops_snapshots", return_value=[]),
            patch("database.get_lea_reports", return_value=[]),
            patch("database.sdat_reply_summary", **reader),
        ):
            from app import create_app

            app = create_app(load_environment=False)
            response = app.test_client().get(
                "/admin/ops", headers={"X-Admin-Token": "test123"}
            )

        assert response.status_code == 200
        assert response.get_json()["sdat_replies"] == (None if fails else summary)

    def test_internal_ops_snapshot_accepts_valid_token(self):
        with (
            patch.dict(
                os.environ,
                {
                    "DATABASE_URL": "postgresql://x:x@localhost/x",
                    "ADMIN_TOKEN": "test123",
                    "INTERNAL_TOKEN": "secret-internal",
                },
            ),
            patch("database.init_db", return_value=True),
            patch("database._connection_pool", MagicMock()),
            patch("database.is_db_available", return_value=True),
            patch("database.save_ops_snapshot", return_value=True),
        ):
            from app import create_app

            app = create_app(load_environment=False)

            client = app.test_client()
            resp = client.post(
                "/api/internal/ops-snapshot",
                json={
                    "source": "openclaw",
                    "category": "openclaw_health",
                    "summary": "Gateway healthy",
                    "payload": {"sessions": 1},
                },
                headers={"X-Internal-Token": "secret-internal"},
            )
            assert resp.status_code == 200

    def test_internal_agentmail_ignores_non_inbound_events(self):
        with (
            patch.dict(
                os.environ,
                {
                    "DATABASE_URL": "postgresql://x:x@localhost/x",
                    "ADMIN_TOKEN": "test123",
                    "INTERNAL_TOKEN": "secret-internal",
                },
            ),
            patch("database.init_db", return_value=True),
            patch("database._connection_pool", MagicMock()),
            patch("database.is_db_available", return_value=True),
            patch("database.save_ops_snapshot", return_value=True) as save_snapshot,
        ):
            from app import create_app

            app = create_app(load_environment=False)

            client = app.test_client()
            resp = client.post(
                "/api/internal/agentmail",
                json={"type": "message.sent"},
                headers={"X-Internal-Token": "secret-internal"},
            )
            assert resp.status_code == 200
            assert resp.get_json()["ignored"] is True
            save_snapshot.assert_not_called()

    def test_internal_agentmail_accepts_agentmail_event_type_payload(self):
        with (
            patch.dict(
                os.environ,
                {
                    "DATABASE_URL": "postgresql://x:x@localhost/x",
                    "ADMIN_TOKEN": "test123",
                    "INTERNAL_TOKEN": "secret-internal",
                },
            ),
            patch("database.init_db", return_value=True),
            patch("database._connection_pool", MagicMock()),
            patch("database.is_db_available", return_value=True),
            patch("database.save_ops_snapshot", return_value=True) as save_snapshot,
            # The mocked pool would match any thread; this mail has no case.
            patch("store.contact_case.append_inbound", return_value=None),
        ):
            from app import create_app

            app = create_app(load_environment=False)

            client = app.test_client()
            resp = client.post(
                "/api/internal/agentmail",
                json={
                    "event_type": "message.received",
                    "event_id": "evt_123",
                    "message": {
                        "message_id": "msg_123",
                        "thread_id": "thd_123",
                        "inbox_id": "hallo@openleg.ch",
                        "from_": ["sender@example.com"],
                        "to": ["hallo@openleg.ch"],
                        "subject": "LEG Anfrage",
                        "timestamp": "2026-06-14T10:05:00Z",
                        "text": "Bitte um Informationen zur LEG.",
                    },
                },
                headers={"X-Internal-Token": "secret-internal"},
            )
            assert resp.status_code == 200
            save_snapshot.assert_called_once()
            kwargs = save_snapshot.call_args.kwargs
            assert kwargs["source"] == "agentmail"
            assert kwargs["category"] == "lea_inbox"
            assert kwargs["summary_text"] == "LEG Anfrage"
            assert kwargs["payload"]["event_type"] == "message.received"
            assert kwargs["payload"]["message_id"] == "msg_123"
            assert kwargs["payload"]["inbox_id"] == "hallo@openleg.ch"
            assert kwargs["payload"]["from_email"] == "sender@example.com"
            assert (
                kwargs["payload"]["text_preview"] == "Bitte um Informationen zur LEG."
            )

    @pytest.mark.parametrize(
        ("store_fails", "fallback_saved", "status"),
        [(True, False, 503), (True, True, 200), (False, False, 200)],
    )
    def test_internal_agentmail_asks_for_a_retry_only_when_the_mail_is_lost(
        self, store_fails, fallback_saved, status
    ):
        from store import contact_case

        threaded = (
            {"side_effect": contact_case.ContactCaseStoreError("down")}
            if store_fails
            else {"return_value": False}
        )
        with (
            patch.dict(
                os.environ,
                {
                    "DATABASE_URL": "postgresql://x:x@localhost/x",
                    "ADMIN_TOKEN": "test123",
                    "INTERNAL_TOKEN": "secret-internal",
                },
            ),
            patch("database.init_db", return_value=True),
            patch("database._connection_pool", MagicMock()),
            patch("database.is_db_available", return_value=True),
            patch("database.save_ops_snapshot", return_value=fallback_saved),
            patch("contact_cases.thread_inbound", **threaded),
        ):
            from app import create_app

            app = create_app(load_environment=False)

            resp = app.test_client().post(
                "/api/internal/agentmail",
                json={
                    "event_type": "message.received",
                    "message": {"thread_id": "thd_1", "text": "Antwort"},
                },
                headers={"X-Internal-Token": "secret-internal"},
            )
            assert resp.status_code == status


class TestAdminOpsRouteExists:
    def test_admin_ops_routes_in_source(self):
        with open(os.path.join(PROJECT_ROOT, "admin.py")) as f:
            content = f.read()
        assert "/admin/ops" in content
        assert "/api/internal/ops-snapshot" in content
        assert "/api/internal/agentmail" in content


class TestAdminRegistryModeration:
    def test_admin_ops_includes_registry_pending_count(self):
        with (
            patch.dict(
                os.environ,
                {
                    "DATABASE_URL": "postgresql://x:x@localhost/x",
                    "ADMIN_TOKEN": "test123",
                    "INTERNAL_TOKEN": "secret-internal",
                },
            ),
            patch("database.init_db", return_value=True),
            patch("database._connection_pool", MagicMock()),
            patch("database.is_db_available", return_value=True),
            patch("database.get_ops_snapshots", return_value=[]),
            patch("database.get_lea_reports", return_value=[]),
            patch("database.list_registry_entries", return_value=[{"id": 1}]),
            patch("database.get_registry_pending_count", return_value=1),
        ):
            from app import create_app

            app = create_app(load_environment=False)

            client = app.test_client()
            resp = client.get(
                "/admin/ops",
                headers={"X-Admin-Token": "test123"},
            )
            assert resp.status_code == 200
            data = json.loads(resp.data)
            assert data["counts"]["registry_pending"] == 1
            assert data["pending_registry"] == [{"id": 1, "vnb_plausible": None}]

    def test_admin_registry_approve_requires_admin_token(self):
        with (
            patch.dict(
                os.environ,
                {
                    "DATABASE_URL": "postgresql://x:x@localhost/x",
                    "ADMIN_TOKEN": "test123",
                    "INTERNAL_TOKEN": "secret-internal",
                },
            ),
            patch("database.init_db", return_value=True),
            patch("database._connection_pool", MagicMock()),
            patch("database.is_db_available", return_value=True),
            patch(
                "database.publish_registry_entry", return_value="published"
            ) as publish,
        ):
            from app import create_app

            app = create_app(load_environment=False)

            client = app.test_client()
            resp = client.post("/admin/registry/1/approve")
            assert resp.status_code == 403
            publish.assert_not_called()

    def test_admin_registry_approve_calls_store_with_published(self):
        with (
            patch.dict(
                os.environ,
                {
                    "DATABASE_URL": "postgresql://x:x@localhost/x",
                    "ADMIN_TOKEN": "test123",
                    "INTERNAL_TOKEN": "secret-internal",
                },
            ),
            patch("database.init_db", return_value=True),
            patch("database._connection_pool", MagicMock()),
            patch("database.is_db_available", return_value=True),
            patch(
                "database.publish_registry_entry", return_value="published"
            ) as publish,
        ):
            from app import create_app

            app = create_app(load_environment=False)

            client = app.test_client()
            resp = client.post(
                "/admin/registry/1/approve",
                headers={"X-Admin-Token": "test123"},
                data={"municipality": "4021"},
            )
            assert resp.status_code in (200, 302)
            publish.assert_called_once_with(1, 4021, without_municipality=False)

    def test_admin_registry_reject_accepts_optional_reason(self):
        with (
            patch.dict(
                os.environ,
                {
                    "DATABASE_URL": "postgresql://x:x@localhost/x",
                    "ADMIN_TOKEN": "test123",
                    "INTERNAL_TOKEN": "secret-internal",
                },
            ),
            patch("database.init_db", return_value=True),
            patch("database._connection_pool", MagicMock()),
            patch("database.is_db_available", return_value=True),
            patch(
                "database.update_registry_entry_moderation", return_value=True
            ) as mock_update,
        ):
            from app import create_app

            app = create_app(load_environment=False)

            client = app.test_client()
            resp = client.post(
                "/admin/registry/1/reject",
                data={"reason": "Duplikat"},
                headers={"X-Admin-Token": "test123"},
            )
            assert resp.status_code in (200, 302)
            mock_update.assert_called_once_with(1, "rejected", "Duplikat")

    def test_admin_ops_html_has_registry_moderation_section(self):
        with open(os.path.join(PROJECT_ROOT, "templates", "admin", "ops.html")) as f:
            content = f.read()
        assert "pending_registry" in content
        assert "/approve" in content
        assert "/reject" in content

    def test_admin_ops_includes_stale_registry_count_and_vnb_plausibility(self):
        stale_entry = {
            "id": 1,
            "name": "LEG Stale",
            "bfs_number": 4021,
            "vnb_name": "Regionalwerke Baden",
            "contact_email": "info@example.ch",
        }
        with (
            patch.dict(
                os.environ,
                {
                    "DATABASE_URL": "postgresql://x:x@localhost/x",
                    "ADMIN_TOKEN": "test123",
                    "INTERNAL_TOKEN": "secret-internal",
                },
            ),
            patch("database.init_db", return_value=True),
            patch("database._connection_pool", MagicMock()),
            patch("database.is_db_available", return_value=True),
            patch("database.get_ops_snapshots", return_value=[]),
            patch("database.get_lea_reports", return_value=[]),
            patch("database.list_registry_entries", return_value=[stale_entry]),
            patch("database.get_registry_pending_count", return_value=1),
            patch(
                "database.get_registry_entries_needing_verification",
                return_value=[stale_entry],
            ),
            patch(
                "database.get_elcom_tariffs",
                return_value=[{"operator_name": "Regionalwerke Baden AG"}],
            ),
        ):
            from app import create_app

            app = create_app(load_environment=False)

            client = app.test_client()
            resp = client.get(
                "/admin/ops",
                headers={"X-Admin-Token": "test123"},
            )
            assert resp.status_code == 200
            data = json.loads(resp.data)
            assert data["counts"]["registry_stale"] == 1
            assert data["pending_registry"][0]["vnb_plausible"] is True
