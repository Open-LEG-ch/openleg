# SPDX-License-Identifier: AGPL-3.0-or-later
"""The private VNB process directory through Flask and PostgreSQL (#1170)."""

import json
import re
from html import unescape

import psycopg2
import pytest

import community_archive
from tests import security_review_fixtures
from tests import test_interest_postgres as interest_postgres_tests
from tests.test_app_organic_routes import _disable_rate_limit_hooks

interest_database = interest_postgres_tests.interest_database

pytestmark = pytest.mark.integration
TOKEN = "synthetic-directory-admin-credential"
DIRECTORY = "/admin/vnb-process-directory"
# Every value an entry holds carries this marker, so a leak shows in any body.
MARKER = "Zqxdirectorymarker"


@pytest.fixture
def web(interest_database, monkeypatch):
    monkeypatch.setenv("ADMIN_TOKEN", TOKEN)
    application = security_review_fixtures.make_web(
        APP_BASE_URL="http://localhost",
        SITE_URL="https://openleg.example",
        SITE_RELEASE_ENABLED=True,
        SITE_TRANSLATIONS_APPROVED=True,
        SESSION_COOKIE_SECURE=False,
    )
    hooks = _disable_rate_limit_hooks(application)
    yield application
    application.before_request_funcs[None] = hooks


def _operator(web):
    client = web.test_client()
    response = client.post("/admin/session", headers={"X-Admin-Token": TOKEN})
    assert response.status_code == 302
    with client.session_transaction() as state:
        csrf = state["admin_csrf"]
    return client, csrf


def _create(client, csrf, name, operator=""):
    return client.post(
        DIRECTORY,
        data={"csrf_token": csrf, "vnb_name": name, "elcom_operator_name": operator},
    )


def _entry_path(response):
    match = re.fullmatch(rf"{DIRECTORY}/(\d+)", response.headers["Location"])
    assert match, response.headers["Location"]
    return match.group(0)


def _fact(client, csrf, path, **fields):
    data = {
        "csrf_token": csrf,
        "kind": "filing_channel",
        "value": "portal",
        "source_kind": "url",
        "source_url": f"https://vnb.example/{MARKER}-source",
        "observed_on": "2026-11-02",
        "verification_status": "unverified",
        **fields,
    }
    return client.post(f"{path}/facts", data=data)


def _building(db, building_id):
    assert db.save_building(
        building_id,
        f"{building_id}@example.invalid",
        {"address": f"Synthetic {building_id} 1", "lat": 47.2, "lon": 8.2},
        {"share_with_neighbors": True},
        verified=True,
        city_id="dietikon",
    )


@pytest.fixture
def legs(interest_database):
    db = interest_database
    for building in ("founder", "member", "resident", "other-founder"):
        _building(db, building)
    own = db.create_community_record("Synthetic LEG", "founder", "simple", "")
    assert db.insert_invited_member(own, "member", "founder")
    assert db.confirm_invited_member(own, "member")
    other = db.create_community_record("Other LEG", "other-founder", "simple", "")
    return {"own": own, "other": other}


@pytest.fixture
def recorded_entry(web, legs):
    """One entry with every kind of private content, linked to both LEGs."""
    client, csrf = _operator(web)
    path = _entry_path(_create(client, csrf, f"{MARKER} Netz AG", f"{MARKER} ElCom"))
    assert _fact(client, csrf, path).status_code == 302
    assert (
        _fact(
            client,
            csrf,
            path,
            kind="sdat_channel",
            value=f"{MARKER} SFTP",
            source_kind="admin_note",
            source_url="",
            source_note=f"{MARKER} phone call",
        ).status_code
        == 302
    )
    for community_id in legs.values():
        response = client.post(
            f"{path}/links", data={"csrf_token": csrf, "community_id": community_id}
        )
        assert response.status_code == 302
    page = client.get(path)
    assert page.status_code == 200 and MARKER in page.text
    return path


def test_admin_creates_lists_and_opens_an_entry(web):
    client, csrf = _operator(web)
    response = _create(client, csrf, "Elektrizitätswerk Beispiel", "EW Beispiel AG")
    assert response.status_code == 302
    path = _entry_path(response)

    listing = client.get(DIRECTORY)
    assert listing.status_code == 200
    assert "Elektrizitätswerk Beispiel" in listing.text
    assert f'href="{path}"' in listing.text
    page = client.get(path)
    assert page.status_code == 200
    assert "Elektrizitätswerk Beispiel" in page.text
    assert "EW Beispiel AG" in page.text


def test_operator_name_is_optional_and_names_are_unique(web):
    client, csrf = _operator(web)
    path = _entry_path(_create(client, csrf, "Netz Ohne ElCom"))
    assert "Betreibername bei der ElCom: -" in client.get(path).text
    duplicate = _create(client, csrf, "  netz ohne elcom ")
    assert duplicate.status_code == 409
    assert client.get(DIRECTORY).text.count("Netz Ohne ElCom") == 1
    assert _create(client, csrf, " ").status_code == 400


def test_admin_renames_an_entry(web):
    client, csrf = _operator(web)
    path = _entry_path(_create(client, csrf, "Alter Name"))
    response = client.post(
        path,
        data={
            "csrf_token": csrf,
            "vnb_name": "Neuer Name",
            "elcom_operator_name": "Neu AG",
        },
    )
    assert response.status_code == 302
    page = client.get(path).text
    assert "Neuer Name" in page and "Neu AG" in page and "Alter Name" not in page


@pytest.mark.parametrize(
    ("name", "status"), [("Belegter Name", 409), (" ", 400)], ids=["duplicate", "blank"]
)
def test_a_refused_edit_keeps_what_the_admin_typed(web, name, status):
    client, csrf = _operator(web)
    _create(client, csrf, "Belegter Name")
    path = _entry_path(_create(client, csrf, "Alter Name", "Alt AG"))
    response = client.post(
        path,
        data={"csrf_token": csrf, "vnb_name": name, "elcom_operator_name": "Neu AG"},
    )
    assert response.status_code == status
    assert 'value="Neu AG"' in response.text
    assert 'value="Alt AG"' not in response.text


def test_changing_a_fact_adds_a_version_and_keeps_the_history(web):
    client, csrf = _operator(web)
    path = _entry_path(_create(client, csrf, "Versionen Netz"))
    assert _fact(client, csrf, path, value="email").status_code == 302
    assert (
        _fact(
            client,
            csrf,
            path,
            value="portal",
            source_kind="admin_note",
            source_url="",
            source_note="Telefon mit dem VNB",
            observed_on="2026-11-20",
            verification_status="confirmed_by_vnb",
        ).status_code
        == 302
    )
    assert (
        _fact(
            client,
            csrf,
            path,
            kind="contact_page",
            value="https://vnb.example/leg",
            verification_status="outdated",
        ).status_code
        == 302
    )

    page = client.get(path).text
    section = page.split('id="fact-filing_channel"')[1].split("</section>")[0]
    rows = re.findall(r"<tr>(.*?)</tr>", section, re.DOTALL)[1:]
    assert len(rows) == 2
    assert "2 (aktuell)" in rows[0] and "Portal" in rows[0]
    assert "Telefon mit dem VNB" in rows[0] and "Vom VNB bestätigt" in rows[0]
    assert "20.11.2026" in rows[0]
    assert "1</th>" in rows[1] and "E-Mail" in rows[1]
    assert re.search(r"https://vnb\.example/", rows[1])
    assert "Nicht verifiziert" in rows[1]
    assert "02.11.2026" in rows[1]
    contact = page.split('id="fact-contact_page"')[1].split("</section>")[0]
    assert re.search(r"https://vnb\.example/leg", contact)
    assert "Veraltet" in contact


@pytest.mark.parametrize(
    "fields",
    [
        {"kind": "unknown"},
        {"value": "fax"},
        {"kind": "digital_signature_accepted", "value": "maybe"},
        {"kind": "contact_page", "value": "javascript:alert(1)"},
        {"verification_status": "verified"},
        {"source_kind": "contact_case"},
        {"source_url": ""},
        {"source_url": "ftp://vnb.example/x"},
        {"source_url": "https://[vnb.example/"},
        {"source_url": "https://vnb.example:abc/"},
        {"kind": "contact_page", "value": "https://[vnb.example/"},
        {"kind": "contact_page", "value": "https://vnb.example:99999/"},
        {"source_kind": "admin_note", "source_note": ""},
        {"observed_on": "2026-02-30"},
        {"observed_on": "2099-01-01"},
        {"kind": "sdat_channel", "value": "x" * 501},
    ],
)
def test_invalid_facts_are_refused_and_not_stored(web, fields):
    client, csrf = _operator(web)
    path = _entry_path(_create(client, csrf, "Prüf Netz"))
    response = _fact(client, csrf, path, **fields)
    assert response.status_code == 400
    assert 'role="alert"' in response.text
    assert "(aktuell)" not in client.get(path).text


def test_fact_history_rejects_updates_and_deletes(interest_database, recorded_entry):
    db = interest_database
    for statement in (
        "UPDATE vnb_process_facts SET value = 'changed'",
        "DELETE FROM vnb_process_facts",
        "TRUNCATE vnb_process_facts",
    ):
        with (
            pytest.raises(psycopg2.Error, match="append-only"),
            db.get_connection() as conn,
            conn.cursor() as cur,
        ):
            cur.execute(statement)
    with db.get_connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT count(*) AS n FROM vnb_process_facts")
        assert cur.fetchone()["n"] > 0


def test_facts_on_a_missing_entry_are_not_found(web):
    client, csrf = _operator(web)
    assert _fact(client, csrf, f"{DIRECTORY}/999999").status_code == 404
    assert client.get(f"{DIRECTORY}/999999").status_code == 404


def test_writes_need_the_admin_csrf_token(web):
    client, _csrf = _operator(web)
    assert _create(client, "forged", "Ohne Token").status_code == 403
    assert "Ohne Token" not in client.get(DIRECTORY).text


def test_a_leg_links_to_at_most_one_entry(web, legs):
    client, csrf = _operator(web)
    first = _entry_path(_create(client, csrf, "Erster Netz"))
    second = _entry_path(_create(client, csrf, "Zweiter Netz"))
    link = {"csrf_token": csrf, "community_id": legs["own"]}

    assert client.post(f"{first}/links", data=link).status_code == 302
    assert "Synthetic LEG" in client.get(first).text
    assert client.post(f"{second}/links", data=link).status_code == 302
    assert "Synthetic LEG" not in client.get(first).text
    assert "Synthetic LEG" in client.get(second).text

    assert client.post(f"{first}/unlink", data=link).status_code == 302
    assert "Synthetic LEG" in client.get(second).text
    assert client.post(f"{second}/unlink", data=link).status_code == 302
    assert "Keine LEG verknüpft." in client.get(second).text


def test_linking_an_unknown_leg_is_refused(web):
    client, csrf = _operator(web)
    path = _entry_path(_create(client, csrf, "Netz Ohne LEG"))
    response = client.post(
        f"{path}/links", data={"csrf_token": csrf, "community_id": "missing"}
    )
    assert response.status_code == 400
    assert "Keine LEG verknüpft." in response.text


def _persona(web, building_id):
    client = web.test_client()
    if building_id:
        with client.session_transaction() as state:
            state["dashboard_building_id"] = building_id
            state["dashboard_csrf_token"] = "persona-csrf"
    return client


PERSONAS = {
    "anonymous": None,
    "resident": "resident",
    "member": "member",
    "leg-admin": "founder",
    "other-leg-admin": "other-founder",
}
# Routes not reachable as a page request, or that end the session.
_SKIPPED_PREFIXES = ("/static", "/admin", "/cron", "/api/internal", "/sandbox")


def _get_rules(web, legs):
    for rule in web.url_map.iter_rules():
        if "GET" not in rule.methods or rule.rule.startswith(_SKIPPED_PREFIXES):
            continue
        if "logout" in rule.rule or set(rule.arguments) - {"community_id"}:
            continue
        for community_id in legs.values() if rule.arguments else [None]:
            yield rule.rule.replace("<community_id>", community_id or "")


@pytest.mark.parametrize("persona", PERSONAS)
def test_directory_routes_refuse_every_non_admin(web, recorded_entry, persona):
    client = _persona(web, PERSONAS[persona])
    for path, method in [
        (DIRECTORY, "GET"),
        (DIRECTORY, "POST"),
        (recorded_entry, "GET"),
        (recorded_entry, "POST"),
        (f"{recorded_entry}/facts", "POST"),
        (f"{recorded_entry}/links", "POST"),
        (f"{recorded_entry}/unlink", "POST"),
    ]:
        response = client.open(
            path,
            method=method,
            data={"csrf_token": "persona-csrf", "vnb_name": "x"},
        )
        assert response.status_code == 403, (persona, path, method)
        assert MARKER not in response.get_data(as_text=True)


@pytest.mark.parametrize("persona", PERSONAS)
def test_no_page_shows_directory_data_to_a_non_admin(
    web, legs, recorded_entry, persona
):
    client = _persona(web, PERSONAS[persona])
    served = 0
    for path in _get_rules(web, legs):
        response = client.get(path)
        served += response.status_code == 200
        assert MARKER.encode() not in response.data, path
    assert served > 20
    if persona == "leg-admin":
        archive = client.get(f"/leg/community/{legs['own']}/archive")
        assert archive.status_code == 200


def test_sitemap_lists_no_directory_content(web, recorded_entry):
    response = web.test_client().get("/sitemap.xml")
    assert response.status_code == 200
    assert "<loc>" in response.text
    assert MARKER not in response.text
    assert "vnb-process" not in response.text


@pytest.mark.parametrize("query", [MARKER, f"{MARKER} Netz AG", "SFTP", "ElCom"])
def test_site_search_finds_no_directory_content(web, recorded_entry, query):
    client = web.test_client()
    page = client.get("/suche", query_string={"q": query})
    assert page.status_code == 200
    # The page repeats the query and its words; results are the only leak.
    results = re.findall(
        r'<a class="site-search-title" href="([^"]+)">(.*?)</a>', page.text, re.DOTALL
    )
    assert all(MARKER not in unescape(href + title) for href, title in results)
    assert "Treffer" in page.text
    suggestions = client.get("/api/search/suggestions", query_string={"q": query})
    assert suggestions.status_code == 200
    hits = [hit for group in suggestions.get_json()["groups"] for hit in group["hits"]]
    assert MARKER not in json.dumps(hits)
    documents = web.extensions["site_search"]._parts
    assert any(part.documents for part in documents.values())
    assert MARKER not in repr(documents)


def test_registry_pages_show_no_directory_content(web, recorded_entry):
    client = web.test_client()
    for path in ("/leg-verzeichnis", "/leg-check"):
        response = client.get(path)
        assert response.status_code == 200, path
        assert MARKER not in response.text


@pytest.mark.parametrize(
    "path",
    [
        "/api/v1/registry",
        f"/api/v1/search?q={MARKER}%20Netz",
        "/api/v1/site/home",
        "/api/v1/openapi.json",
    ],
)
def test_public_api_returns_no_directory_content(web, recorded_entry, path):
    response = web.test_client().get(path)
    assert response.status_code == 200, path
    body = response.get_json()
    if "query" in body:
        assert body["results"] == []
        body.pop("query")
    assert MARKER not in json.dumps(body)


def test_community_archive_export_holds_no_directory_content(web, legs, recorded_entry):
    archive = community_archive.export_community_archive(legs["own"])
    assert legs["own"].encode() in archive
    assert MARKER.encode() not in archive
    assert b"vnb_process" not in archive
