# SPDX-License-Identifier: AGPL-3.0-or-later
"""An admin turns what a contact case says into a VNB process directory fact."""

import html
import re
from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest

from store import contact_case
from store import vnb_process_directory as directory_store
from tests import test_contact_cases_postgres as contact_tests

app_module = contact_tests.app_module
interest_database = contact_tests.interest_database
contact = contact_tests.contact

ADMIN_TOKEN = contact_tests.ADMIN_TOKEN
NOW = contact_tests.NOW
PAST_HORIZON = contact_tests.PAST_HORIZON
PUBLIC_TOPICS = contact_tests.PUBLIC_TOPICS
_case_with_status = contact_tests._case_with_status
_form_token = contact_tests._form_token
_inbound = contact_tests._inbound
_only_case = contact_tests._only_case
_operator = contact_tests._operator
_post_event = contact_tests._post_event
_submit = contact_tests._submit

pytestmark = pytest.mark.integration


def _entry(name="Netz Beispiel AG"):
    return directory_store.create_entry(name, None, created_by="test")


def _fact_form(entry_id, csrf, **overrides):
    return {
        "entry_id": str(entry_id),
        "kind": "filing_channel",
        "value": "portal",
        "observed_on": datetime.now(ZoneInfo("Europe/Zurich")).date().isoformat(),
        "verification_status": "confirmed_by_vnb",
        "csrf_token": csrf,
        **overrides,
    }


def _fact_count(db):
    with db.get_connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT count(*) AS n FROM vnb_process_facts")
        return cur.fetchone()["n"]


def _case_state(case_id):
    case = contact_case.get_case(case_id)
    return (
        case["status"],
        case["updated_at"],
        [m["id"] for m in contact_case.list_messages(case_id)],
        contact_case.list_events(case_id),
    )


def test_an_admin_applies_a_fact_with_the_case_as_its_source(contact):
    _submit(contact.web.test_client())
    case = _only_case()
    entry_id = _entry()
    operator, csrf = _operator(contact.web)
    before = _case_state(case["id"])

    response = operator.post(
        f"/admin/contact-cases/{case['id']}/facts",
        data=_fact_form(entry_id, csrf),
    )

    assert response.status_code == 303
    assert response.headers["Location"].endswith(f"/admin/contact-cases/{case['id']}")
    (fact,) = directory_store.get_entry(entry_id)["facts"]
    assert fact["kind"] == "filing_channel"
    assert fact["value"] == "portal"
    assert fact["version"] == 1
    assert fact["source_kind"] == "contact_case"
    assert fact["source_case_id"] == str(case["id"])
    assert fact["verification_status"] == "confirmed_by_vnb"
    # Applying a fact is not a reply: status and logs stay as they were.
    assert _case_state(case["id"]) == before
    assert contact.sender.replies == []

    case_page = operator.get(f"/admin/contact-cases/{case['id']}").text
    assert f'href="/admin/vnb-process-directory/{entry_id}"' in case_page
    assert "Netz Beispiel AG" in case_page
    entry_page = operator.get(f"/admin/vnb-process-directory/{entry_id}").text
    assert f'href="/admin/contact-cases/{case["id"]}"' in entry_page
    assert html.escape(case["reference"]) in entry_page


def test_a_second_application_adds_the_next_version(contact):
    _submit(contact.web.test_client())
    case = _only_case()
    entry_id = _entry()
    operator, csrf = _operator(contact.web)
    path = f"/admin/contact-cases/{case['id']}/facts"

    for value in ("portal", "email"):
        assert (
            operator.post(
                path, data=_fact_form(entry_id, csrf, value=value)
            ).status_code
            == 303
        )

    facts = directory_store.get_entry(entry_id)["facts"]
    assert [(f["version"], f["value"]) for f in facts] == [(2, "email"), (1, "portal")]


def test_applying_needs_an_admin_session_and_csrf(contact):
    _submit(contact.web.test_client())
    case = _only_case()
    entry_id = _entry()
    path = f"/admin/contact-cases/{case['id']}/facts"
    operator, _csrf = _operator(contact.web)
    anonymous = contact.web.test_client()
    form = _fact_form(entry_id, "wrong")

    assert anonymous.post(path, data=form).status_code == 403
    assert (
        anonymous.post(
            path, data=form, headers={"X-Admin-Token": ADMIN_TOKEN}
        ).status_code
        == 403
    )
    assert operator.post(path, data=form).status_code == 403
    assert _fact_count(contact.db) == 0


def test_an_invalid_application_writes_nothing_and_keeps_the_input(contact):
    _submit(contact.web.test_client())
    case = _only_case()
    entry_id = _entry()
    operator, csrf = _operator(contact.web)
    path = f"/admin/contact-cases/{case['id']}/facts"

    for overrides in (
        {"kind": "unknown"},
        {"value": "fax"},
        {"verification_status": "maybe"},
        {"observed_on": "2999-01-01"},
        {"entry_id": str(entry_id + 999)},
        {"entry_id": "x"},
        {"source_kind": "url", "source_url": "https://example.ch"},
    ):
        response = operator.post(path, data={**_fact_form(entry_id, csrf), **overrides})
        if "source_kind" in overrides:
            # The source is always this case, whatever the form claims.
            assert response.status_code == 303
            continue
        assert response.status_code == 400, overrides
        assert 'role="alert"' in response.text

    facts = directory_store.get_entry(entry_id)["facts"]
    assert [f["source_kind"] for f in facts] == ["contact_case"]
    assert (
        operator.post(
            "/admin/contact-cases/999999/facts", data=_fact_form(entry_id, csrf)
        ).status_code
        == 404
    )


def test_no_form_or_inbound_email_writes_a_directory_fact(contact):
    _entry()
    for spec in PUBLIC_TOPICS.values():
        client = contact.web.test_client()
        token = _form_token(client, spec.path)
        response = client.post(
            spec.path, data={"form_token": token, "website": "", **spec.fields}
        )
        assert response.status_code == 200
    cases = contact_case.list_cases()
    assert len(cases) == len(PUBLIC_TOPICS)

    for index, case in enumerate(cases):
        reply = _inbound(case["thread_id"], message_id=f"in-{index}")
        assert _post_event(contact.web.test_client(), reply).status_code == 200

    assert _fact_count(contact.db) == 0


def test_purge_keeps_a_cited_case_and_deletes_an_uncited_one(contact):
    cited = _case_with_status(contact.db, "closed", at=PAST_HORIZON)
    uncited = _case_with_status(contact.db, "closed", at=PAST_HORIZON)
    entry_id = _entry()
    assert directory_store.record_fact(
        entry_id,
        {
            "kind": "sdat_capability",
            "value": "yes",
            "source_kind": "contact_case",
            "source_case_id": str(cited),
            "observed_on": date(2025, 1, 1),
            "verification_status": "unverified",
        },
        recorded_by="test",
    )

    assert contact_case.purge_closed_cases(now=NOW) == {
        "cases_deleted": 1,
        "cited_cases_kept": 1,
    }
    assert contact_case.get_case(cited) is not None
    assert contact_case.get_case(uncited) is None


def test_a_fact_cannot_cite_a_case_that_is_gone(contact):
    entry_id = _entry()
    try:
        directory_store.record_fact(
            entry_id,
            {
                "kind": "sdat_capability",
                "value": "yes",
                "source_kind": "contact_case",
                "source_case_id": "999999",
                "observed_on": date(2025, 1, 1),
                "verification_status": "unverified",
            },
            recorded_by="test",
        )
    except directory_store.SourceCaseMissing:
        pass
    else:
        raise AssertionError("a missing case must not be cited")
    assert _fact_count(contact.db) == 0


def test_the_case_page_offers_every_entry_and_fact_kind(contact):
    _submit(contact.web.test_client())
    case = _only_case()
    first, second = _entry("Netz A"), _entry("Netz B")
    operator, _csrf = _operator(contact.web)

    page = operator.get(f"/admin/contact-cases/{case['id']}").text

    form = re.search(
        r'<form[^>]*action="/admin/contact-cases/\d+/facts".*?</form>', page, re.DOTALL
    )
    assert form
    for entry_id in (first, second):
        assert f'<option value="{entry_id}"' in form[0]
    for kind in ("filing_channel", "contact_page"):
        assert f'<option value="{kind}"' in form[0]


def test_an_entry_id_past_nine_digits_is_accepted(contact):
    with contact.db.get_connection() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT setval(pg_get_serial_sequence('vnb_process_entries', 'entry_id'),"
            " 999999999)"
        )
        conn.commit()
    entry_id = _entry()
    _submit(contact.web.test_client())
    case = _only_case()
    operator, csrf = _operator(contact.web)

    too_large = operator.post(
        f"/admin/contact-cases/{case['id']}/facts",
        data=_fact_form(2**31, csrf),
    )
    applied = operator.post(
        f"/admin/contact-cases/{case['id']}/facts",
        data=_fact_form(entry_id, csrf),
    )

    assert entry_id == 1000000000
    assert too_large.status_code == 400
    assert applied.status_code == 303
    assert len(directory_store.get_entry(entry_id)["facts"]) == 1


def test_free_text_that_matches_a_choice_label_stays_untranslated(contact):
    _submit(contact.web.test_client())
    case = _only_case()
    entry_id = _entry()
    operator, csrf = _operator(contact.web)
    response = operator.post(
        f"/admin/contact-cases/{case['id']}/facts",
        data=_fact_form(entry_id, csrf, kind="shared_portal", value="Portal"),
    )

    page = operator.get(f"/admin/contact-cases/{case['id']}?lang=fr-CH").text

    assert response.status_code == 303
    assert re.search(r"= Portal\b", page)
    assert "= Portail" not in page


@pytest.mark.parametrize("lang", ["de-CH", "fr-CH", "it-CH", "en"])
def test_the_case_page_renders_each_cited_fact_in_the_viewer_language(
    contact, lang, monkeypatch
):
    from tests.test_vnb_process_directory import RECORDED_FACTS, RENDERED_FACTS

    # Italian and English need the released language set.
    monkeypatch.setitem(contact.web.config, "SITE_RELEASE_ENABLED", True)
    _submit(contact.web.test_client())
    case = _only_case()
    entry_id = _entry()
    operator, csrf = _operator(contact.web)
    for fact in RECORDED_FACTS:
        response = operator.post(
            f"/admin/contact-cases/{case['id']}/facts",
            data=_fact_form(entry_id, csrf, **fact),
        )
        assert response.status_code == 303

    page = operator.get(
        f"/admin/contact-cases/{case['id']}", query_string={"lang": lang}
    )

    assert page.status_code == 200
    rows = re.findall(
        r"^\s*(.+?) = (.*?)\n\s*\([^,\n]*\d+, (.+?),\s*$", page.text, re.MULTILINE
    )
    assert [tuple(map(html.unescape, row)) for row in rows] == RENDERED_FACTS[lang]
