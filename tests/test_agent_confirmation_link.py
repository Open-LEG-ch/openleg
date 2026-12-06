# SPDX-License-Identifier: AGPL-3.0-or-later
"""An admin can follow or find an agent's confirmation link (#1066)."""

import re
import uuid

import pytest
from psycopg2.extras import Json

import database as db
from tests.test_dashboard_access_routes import _set_session
from tests.test_leg_invoices_postgres import (
    ADMIN,
    AUDITOR,
    COMMUNITY,
    OTHER,
    PARTICIPANT,
    app_module,  # noqa: F401
    interest_database,  # noqa: F401
    workspace,  # noqa: F401
)

pytestmark = pytest.mark.integration
OVERVIEW = f"/leg/dashboard?cid={COMMUNITY}"
FINGERPRINT = "f" * 64


def _pending(community=COMMUNITY, *, state="awaiting_confirmation", expired=False):
    client = str(uuid.uuid4())
    request_id = str(uuid.uuid4())
    with db.get_connection() as conn, conn.cursor() as cur:
        cur.execute(
            """INSERT INTO operator_api_clients
               (id,community_id,created_by,name,capabilities,token_hash,actor_kind,agent_label)
               VALUES (%s,%s,%s,'Agent',%s,%s,'agent','Claude Code (Büro)')""",
            (client, community, ADMIN, Json(["membership.mutate"]), uuid.uuid4().hex),
        )
        cur.execute(
            """INSERT INTO agent_confirmation_requests
               (request_id,community_id,client_id,kind,identity,command,canonical_payload,
                payload_fingerprint,adapter_key,preview,actor,state,confirmed_by,result,
                expires_at)
               VALUES (%s,%s,%s,'membership',%s,%s,%s,%s,'manual',%s,%s,%s,%s,%s,
                       now() + (%s * interval '1 hour'))""",
            (
                request_id,
                community,
                client,
                request_id,
                Json(
                    {
                        "mutation_id": request_id,
                        "participant_id": PARTICIPANT,
                        "mutation_type": "change",
                        "effective_date": "2026-12-01",
                        "source_agreement_id": "agreement",
                        "after": {"role": "member"},
                    }
                ),
                # The full manifest vnb_exchange builds; the page shows each field.
                Json(
                    {
                        "adapter_key": "manual",
                        "contract_version": "vnb-membership/1",
                        "mutation_id": request_id,
                        "community_id": community,
                        "participant_id": PARTICIPANT,
                        "mutation_type": "change",
                        "effective_date": "2026-12-01",
                        "source_agreement_id": "agreement",
                        "before": {"role": "member"},
                        "after": {"role": "member"},
                    }
                ),
                FINGERPRINT,
                Json({"intended_action": "prepare_manual_package", "recipient": "x"}),
                Json({"actor_kind": "agent", "agent_label": "Claude Code (Büro)"}),
                state,
                ADMIN if state == "confirmed" else None,
                Json({"state": "prepared"}) if state == "confirmed" else None,
                -1 if expired else 72,
            ),
        )
    return f"/leg/community/{community}/operator-api/confirmations/{request_id}"


def _without_nonce(text):
    # The CSP nonce differs per response; nothing else may.
    return re.sub(r'nonce="[^"]*"', 'nonce=""', text)


def _signed_out(client):
    with client.session_transaction() as state:
        state.pop("dashboard_building_id", None)


def test_signed_out_link_explains_sign_in_and_reveals_nothing(workspace):  # noqa: F811
    url = _pending()
    request_id = url.rsplit("/", 1)[1]
    _signed_out(workspace)
    urls = [
        url,
        url.replace(request_id, str(uuid.uuid4())),
        url.replace(COMMUNITY, OTHER),
    ]
    responses = [workspace.get(u) for u in urls]

    def body(response, requested):
        # Language links repeat the caller's own URL; that is not a leak.
        return _without_nonce(response.get_data(as_text=True)).replace(
            requested, "/requested"
        )

    first = responses[0]
    assert first.mimetype == "text/html"
    text = body(first, url)
    assert "Melden Sie sich" in text
    assert "Dashboard" in text
    for leaked in (
        request_id,
        FINGERPRINT,
        PARTICIPANT,
        "Claude Code",
        "Mitgliedermutation",
    ):
        assert leaked not in text
    # Same answer whether the request exists, does not exist, or is elsewhere.
    assert {r.status_code for r in responses} == {first.status_code}
    assert {body(r, u) for r, u in zip(responses, urls, strict=True)} == {text}
    posts = [
        workspace.post(url, headers={"X-CSRF-Token": "csrf"}),
        workspace.post(
            url.replace(request_id, str(uuid.uuid4())),
            headers={"X-CSRF-Token": "csrf"},
        ),
    ]
    assert {r.status_code for r in posts} == {403}
    assert posts[0].get_json() == posts[1].get_json()


def test_signed_in_denials_are_unchanged(workspace):  # noqa: F811
    url = _pending()
    request_id = url.rsplit("/", 1)[1]
    with db.get_connection() as conn, conn.cursor() as cur:
        # A plain member here who administers another LEG.
        cur.execute(
            """INSERT INTO community_members
               (community_id, building_id, role, status, access_roles)
               VALUES (%s, %s, 'admin', 'confirmed', %s)""",
            (OTHER, PARTICIPANT, Json([])),
        )
    assert db.save_building(
        "stranger",
        "stranger@example.invalid",
        {"address": "Fremdweg 1", "lat": 47.2, "lon": 8.2},
        {},
        verified=True,
    )
    _set_session(workspace, ADMIN, "csrf")
    assert workspace.get(url).status_code == 200
    assert workspace.get(url.replace(request_id, str(uuid.uuid4()))).status_code == 404
    assert workspace.get(url.replace(COMMUNITY, OTHER)).status_code == 404
    _set_session(workspace, "stranger", "csrf")
    assert workspace.get(url).status_code == 404
    _set_session(workspace, PARTICIPANT, "csrf")
    assert workspace.get(url).status_code == 403
    _set_session(workspace, AUDITOR, "csrf")
    assert workspace.get(url).status_code == 403


@pytest.mark.parametrize("sharing", [False, True])
def test_member_gets_403_whatever_their_sharing_consent(workspace, sharing):  # noqa: F811
    # Neighbour-sharing consent decides what others see, not whether the
    # viewer belongs to the LEG (#1089).
    url = _pending()
    with db.get_connection() as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE consents SET share_with_neighbors=%s WHERE building_id IN (%s,%s)",
            (sharing, PARTICIPANT, AUDITOR),
        )
        assert cur.rowcount == 2
    for viewer in (PARTICIPANT, AUDITOR):
        _set_session(workspace, viewer, "csrf")
        assert workspace.get(url).status_code == 403
        denied = workspace.post(url, data={"csrf_token": "csrf"})
        assert denied.status_code == 403
        assert denied.get_json()["error"] == "Confirmation denied"


def test_outsider_post_is_not_found(workspace):  # noqa: F811
    url = _pending()
    assert db.save_building(
        "stranger",
        "stranger@example.invalid",
        {"address": "Fremdweg 1", "lat": 47.2, "lon": 8.2},
        {},
        verified=True,
    )
    _set_session(workspace, "stranger", "csrf")
    response = workspace.post(url, data={"csrf_token": "csrf"})
    assert response.status_code == 404


@pytest.mark.parametrize("status", ["invited", "rejected", "left"])
def test_a_household_not_confirmed_in_the_leg_gets_404(workspace, status):  # noqa: F811
    url = _pending()
    missing = url.rsplit("/", 1)[0] + "/" + str(uuid.uuid4())
    with db.get_connection() as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE community_members SET status=%s WHERE community_id=%s AND building_id=%s",
            (status, COMMUNITY, PARTICIPANT),
        )
        assert cur.rowcount == 1
    _set_session(workspace, PARTICIPANT, "csrf")
    # An existing and a missing request look the same from outside.
    for target in (url, missing):
        assert workspace.get(target).status_code == 404
        assert workspace.post(target, data={"csrf_token": "csrf"}).status_code == 404


def test_admin_overview_lists_open_agent_requests(workspace):  # noqa: F811
    open_url = _pending()
    expired_url = _pending(expired=True)
    confirmed_url = _pending(state="confirmed")
    other_url = _pending(OTHER)
    _set_session(workspace, ADMIN, "csrf")
    response = workspace.get(OVERVIEW)
    assert response.status_code == 200
    text = response.get_data(as_text=True)
    assert "Agentenanfragen" in text
    assert f'href="{open_url}"' in text
    assert "Claude Code (Büro)" in text
    for hidden in (expired_url, confirmed_url, other_url):
        assert hidden not in text
    assert workspace.get(open_url).status_code == 200


@pytest.mark.parametrize("viewer", [PARTICIPANT, AUDITOR])
def test_non_admin_overview_lists_no_agent_requests(workspace, viewer):  # noqa: F811
    url = _pending()
    _set_session(workspace, viewer, "csrf")
    response = workspace.get(OVERVIEW)
    assert response.status_code == 200
    text = response.get_data(as_text=True)
    assert url not in text
    assert "Agentenanfragen" not in text
