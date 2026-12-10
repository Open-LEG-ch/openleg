# SPDX-License-Identifier: AGPL-3.0-or-later
"""The confirmation page shows every fact an admin approves for the VNB (#1064)."""

import json
from html.parser import HTMLParser

import pytest

from tests import operator_contract_helpers as helpers
from tests.test_agent_confirmation import prepare
from tests.test_operator_previews import MEMBERSHIP

interest_database = helpers.interest_database
operator_http = helpers.operator_http

pytestmark = pytest.mark.integration

# Fields that identify the adapter contract, not facts the admin approves.
UNSHOWN = {"adapter_key", "contract_version"}


VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta"}


class Facts(HTMLParser):
    """Collect the text of every element the page marks as a manifest fact."""

    def __init__(self):
        super().__init__()
        self.fields = {}
        self.facts = {}
        self.documents = []
        self.forms = 0
        self.unwrapped = []
        self._open = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "form":
            self.forms += 1
        if tag in VOID:
            return
        if "data-document" in attrs:
            self.documents.append({})
        mark = None
        for key in (
            "data-manifest-field",
            "data-fact",
            "data-document-field",
        ):
            if key in attrs:
                mark = (key, attrs[key])
        # Containers hold facts, not a value of their own.
        container = mark in {
            ("data-manifest-field", name) for name in ("before", "after", "documents")
        }
        # Values sit in <pre>: it never wraps, so no space hangs at a break.
        # Each scrolls with a tab stop and is a named group for keyboard users.
        if (
            mark
            and not container
            and (
                tag != "pre"
                or attrs.get("tabindex") != "0"
                or attrs.get("role") != "group"
                or not (attrs.get("aria-label") or "").strip()
            )
        ):
            self.unwrapped.append(mark)
        self._open.append((tag, mark, []))

    def handle_endtag(self, tag):
        while self._open:
            name, mark, parts = self._open.pop()
            if mark is not None:
                # Raw text: the page must not hide whitespace in values.
                text = "".join(parts)
                key, field = mark
                if key == "data-manifest-field":
                    self.fields[field] = text
                elif key == "data-fact":
                    group = next(
                        m[1]
                        for _, m, _ in reversed(self._open)
                        if m is not None and m[0] == "data-manifest-field"
                    )
                    self.facts.setdefault(group, {})[field] = text
                else:
                    self.documents[-1][field] = text
            if name == tag:
                return

    def handle_data(self, data):
        for _, _, parts in self._open:
            parts.append(data)


def prepare_page(http):
    from pathlib import Path

    from jinja2 import FileSystemLoader

    root = Path(__file__).resolve().parents[1]
    http.app.jinja_loader = FileSystemLoader(root / "templates")
    http.app.config.update(
        BABEL_DEFAULT_LOCALE="de_CH",
        BABEL_TRANSLATION_DIRECTORIES=str(root / "translations"),
    )
    prepare(http)
    http.app.jinja_env.globals.update(supported_locales={}, current_locale="de-CH")


def json_facts(page, group):
    """Before/after facts are JSON literals, so their types stay visible."""
    return {key: json.loads(text) for key, text in page.facts[group].items()}


def pending(http, suffix, payload):
    response = http.request("POST", suffix, json=payload)
    assert response.status_code == 202, response.json
    assert response.json["state"] == "awaiting_confirmation"
    with http.db.get_connection() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT canonical_payload FROM agent_confirmation_requests WHERE request_id=%s",
            (response.json["request_id"],),
        )
        manifest = cur.fetchone()["canonical_payload"]
    page = http.client.get(response.json["confirmation_url"])
    assert page.status_code == 200
    parser = Facts()
    parser.feed(page.get_data(as_text=True))
    # Browsers collapse whitespace unless the element preserves it.
    assert parser.unwrapped == []
    return response.json, manifest, page.get_data(as_text=True), parser


def test_membership_page_renders_every_manifest_fact(operator_http):
    http = operator_http
    prepare_page(http)
    _, manifest, text, page = pending(http, "/membership-mutations", MEMBERSHIP)
    assert manifest["source_agreement_id"] == MEMBERSHIP["source_agreement_id"]
    shown = set(manifest) - UNSHOWN
    # A new manifest field fails here until the page shows it.
    assert set(page.fields) == shown
    for key in shown - {"before", "after"}:
        assert json.loads(page.fields[key]) == manifest[key], key
    for group in ("before", "after"):
        assert json_facts(page, group) == manifest[group]
    # Canonical facts, not the agent's input: after carries the full record.
    assert set(manifest["after"]) > set(MEMBERSHIP["after"])
    # Nothing about the participant beyond the manifest reaches the page.
    assert "contract@example.invalid" not in text
    assert "Fictional 1" not in text
    # Confirm and, since #1065, reject; both post back with the CSRF token.
    assert page.forms == 2
    assert text.count('name="csrf_token"') == 2


@pytest.mark.parametrize("mutation_type", ["exit"])
def test_membership_page_shows_derived_status(operator_http, mutation_type):
    http = operator_http
    prepare_page(http)
    payload = {key: value for key, value in MEMBERSHIP.items() if key != "after"} | {
        "mutation_type": mutation_type,
        "mutation_id": "derived",
    }
    _, manifest, _, page = pending(http, "/membership-mutations", payload)
    # The agent sent no after; the page still shows the derived status.
    assert manifest["after"]["status"] == "exited"
    assert json_facts(page, "after")["status"] == "exited"
    assert json_facts(page, "before")["status"] == "confirmed"


def test_formation_page_lists_every_document(operator_http):
    http = operator_http
    prepare_page(http)
    with http.db.get_connection() as conn, conn.cursor() as cur:
        cur.execute(
            "INSERT INTO leg_documents(community_id,doc_type,filename,pdf_data,signing_status) VALUES (%s,'participation_agreement','second.pdf',%s,'completed')",
            (http.community_id, b"second synthetic signed document"),
        )
    _, manifest, _, page = pending(http, "/formation/submissions", {})
    assert len(manifest["documents"]) == 2
    assert set(page.fields) == set(manifest) - UNSHOWN
    assert json.loads(page.fields["community_id"]) == manifest["community_id"]
    assert [
        {key: json.loads(text) for key, text in document.items()}
        for document in page.documents
    ] == manifest["documents"]


def test_page_names_the_requesting_agent(operator_http):
    http = operator_http
    prepare_page(http)
    with http.db.get_connection() as conn, conn.cursor() as cur:
        cur.execute("UPDATE operator_api_clients SET agent_label='Claude Code (Büro)'")
    _, _, text, _ = pending(http, "/membership-mutations", MEMBERSHIP)
    assert "Claude Code (Büro)" in text


def test_page_has_a_fallback_for_an_unlabelled_agent(operator_http):
    http = operator_http
    prepare_page(http)
    _, _, text, _ = pending(http, "/membership-mutations", MEMBERSHIP)
    assert "Agent ohne Bezeichnung" in text
    assert http.credential["id"] in text


def test_agent_values_render_as_escaped_text(operator_http):
    http = operator_http
    prepare_page(http)
    with http.db.get_connection() as conn, conn.cursor() as cur:
        cur.execute("UPDATE operator_api_clients SET agent_label='<i>agent</i>'")
    payload = {
        **MEMBERSHIP,
        "source_agreement_id": "<script>alert(1)</script>",
        "after": {"role": "<b>admin</b>"},
    }
    _, _, text, page = pending(http, "/membership-mutations", payload)
    assert "<script>alert(1)</script>" not in text
    # JSON literals escape markup characters as \\u003c and \\u003e.
    assert "\\u003cscript\\u003ealert(1)\\u003c/script\\u003e" in text
    assert "<i>agent</i>" not in text
    assert json.loads(page.fields["source_agreement_id"]) == "<script>alert(1)</script>"
    assert "<b>admin</b>" not in text
    assert json_facts(page, "after")["role"] == "<b>admin</b>"


def _business_rows(http):
    with http.db.get_connection() as conn, conn.cursor() as cur:
        counts = {}
        for table in (
            "vnb_mutation_cases",
            "vnb_mutation_events",
            "agent_confirmation_requests",
        ):
            cur.execute(f"SELECT count(*) AS n FROM {table}")
            counts[table] = cur.fetchone()["n"]
        return counts


def test_replay_of_a_recorded_mutation_creates_no_request(operator_http):
    """An exact replay sends nothing new, so there is nothing to confirm."""
    http = operator_http
    prepare_page(http)
    with http.db.get_connection() as conn, conn.cursor() as cur:
        cur.execute("UPDATE operator_api_clients SET actor_kind='service'")
    recorded = http.request("POST", "/membership-mutations", json=MEMBERSHIP)
    assert recorded.status_code == 202
    assert "case_id" in recorded.json
    before = _business_rows(http)
    with http.db.get_connection() as conn, conn.cursor() as cur:
        cur.execute("UPDATE operator_api_clients SET actor_kind='agent'")
    replay = http.request("POST", "/membership-mutations", json=MEMBERSHIP)
    assert replay.status_code == 202
    assert {k: replay.json[k] for k in ("state", "case_id", "event_id")} == {
        k: recorded.json[k] for k in ("state", "case_id", "event_id")
    }
    assert "confirmation_url" not in replay.json
    assert _business_rows(http) == before


def test_stored_request_without_facts_cannot_be_confirmed(operator_http):
    """Before #1064 a replay stored a request without facts; it stays unconfirmable."""
    import database as db
    import operator_actor
    import vnb_exchange

    http = operator_http
    prepare_page(http)
    with http.db.get_connection() as conn, conn.cursor() as cur:
        cur.execute("UPDATE operator_api_clients SET actor_kind='service'")
    assert (
        http.request("POST", "/membership-mutations", json=MEMBERSHIP).status_code
        == 202
    )
    with http.db.get_connection() as conn, conn.cursor() as cur:
        cur.execute("UPDATE operator_api_clients SET actor_kind='agent'")
    # What the agent path stored for an exact replay before this change.
    command = vnb_exchange.ParticipantMutationSubmission(
        MEMBERSHIP["mutation_id"],
        http.community_id,
        MEMBERSHIP["participant_id"],
        "contract-admin",
        MEMBERSHIP["mutation_type"],
        MEMBERSHIP["effective_date"],
        MEMBERSHIP["source_agreement_id"],
        MEMBERSHIP["after"],
    )
    preview = vnb_exchange.submit_membership_mutation(command, dry_run=True)
    assert preview.canonical_payload is None
    client = {"id": http.credential["id"], "actor_kind": "agent"}
    with operator_actor.acting_as(client):
        row = db.create_agent_confirmation_request(
            "membership", command, client, preview
        )
    before = _business_rows(http)
    url = (
        f"/leg/community/{http.community_id}/operator-api/confirmations/"
        f"{row['request_id']}"
    )
    page = http.client.get(url)
    assert page.status_code == 200
    parser = Facts()
    html = page.get_data(as_text=True)
    parser.feed(html)
    # Rejecting needs no facts (CodeRabbit on #1116): only that form remains.
    assert parser.forms == 1
    assert f'action="{url}/reject"' in html
    assert "Anfrage bestätigen</button>" not in html
    assert parser.fields == {}
    assert "kann nicht bestätigt werden" in html
    confirmed = http.client.post(url, headers={"X-CSRF-Token": "csrf"})
    assert confirmed.status_code == 409
    assert _business_rows(http) == before
    with http.db.get_connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT state FROM agent_confirmation_requests")
        assert cur.fetchone()["state"] == "awaiting_confirmation"
    rejected = http.client.post(url + "/reject", data={"csrf_token": "csrf"})
    assert rejected.status_code == 303
    assert _business_rows(http) == before
    with http.db.get_connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT state FROM agent_confirmation_requests")
        assert cur.fetchone()["state"] == "rejected"


@pytest.mark.parametrize("roles", [["operations", "billing"], ["operations, billing"]])
def test_list_facts_keep_item_boundaries(operator_http, roles):
    """Two different manifests must never render the same."""
    http = operator_http
    prepare_page(http)
    payload = {**MEMBERSHIP, "after": {"access_roles": roles}}
    _, manifest, _, page = pending(http, "/membership-mutations", payload)
    assert manifest["after"]["access_roles"] == roles
    assert json_facts(page, "after")["access_roles"] == roles


def test_confirmed_request_answers_its_own_replay_only(operator_http):
    """A replay after confirmation keeps its owner and response (#1064 review)."""
    http = operator_http
    prepare_page(http)
    first = http.request("POST", "/membership-mutations", json=MEMBERSHIP)
    assert first.status_code == 202
    confirmed = http.client.post(
        first.json["confirmation_url"], headers={"X-CSRF-Token": "csrf"}
    )
    assert confirmed.status_code == 200
    replay = http.request("POST", "/membership-mutations", json=MEMBERSHIP)
    assert replay.status_code == 202
    assert replay.json["state"] == "confirmed"
    assert replay.json["request_id"] == first.json["request_id"]
    assert replay.json["confirmation_url"] == first.json["confirmation_url"]
    http.headers, _ = http.credential_headers(["membership.mutate"])
    with http.db.get_connection() as conn, conn.cursor() as cur:
        cur.execute("UPDATE operator_api_clients SET actor_kind='agent'")
    other = http.request("POST", "/membership-mutations", json=MEMBERSHIP)
    assert other.status_code == 409


def test_null_and_dash_facts_render_differently(operator_http):
    """JSON null and the string "-" are different facts for the VNB."""
    http = operator_http
    prepare_page(http)
    texts = []
    for mutation_id, role in (("null-role", None), ("dash-role", "-")):
        payload = {**MEMBERSHIP, "mutation_id": mutation_id, "after": {"role": role}}
        _, manifest, _, page = pending(http, "/membership-mutations", payload)
        assert manifest["after"]["role"] == role
        assert json_facts(page, "after")["role"] == role
        texts.append(page.facts["after"]["role"])
    assert texts[0] != texts[1]


@pytest.mark.parametrize(
    ("role", "agreement"),
    [
        ("operations billing", "agreement A"),
        ("operations  billing", "agreement  A"),
        (" operations", "agreement A "),
        # Where a narrow screen would wrap (#1064 review, 390 px).
        ("operations", "A" * 33 + " ID"),
        ("operations", "A" * 33 + "  ID"),
    ],
)
def test_whitespace_in_facts_stays_visible(operator_http, role, agreement):
    """Values differing only in spaces are different facts for the VNB."""
    http = operator_http
    prepare_page(http)
    payload = {
        **MEMBERSHIP,
        "mutation_id": f"space-{len(role)}-{len(agreement)}-{agreement[-4:].strip()}",
        "source_agreement_id": agreement,
        "after": {"role": role},
    }
    _, manifest, _, page = pending(http, "/membership-mutations", payload)
    assert manifest["source_agreement_id"] == agreement
    # The exact characters reach the page; quotes mark the edges.
    assert page.fields["source_agreement_id"] == json.dumps(agreement)
    assert page.facts["after"]["role"] == json.dumps(role)
