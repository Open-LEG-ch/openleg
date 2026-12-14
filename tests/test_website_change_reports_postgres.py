# SPDX-License-Identifier: AGPL-3.0-or-later
"""The website monitor reports VNB page changes as contact cases (#1186)."""

from datetime import date

import pytest

from store import contact_case
from store import vnb_process_directory as directory_store
from tests import test_contact_cases_postgres as contact_tests

app_module = contact_tests.app_module
interest_database = contact_tests.interest_database
contact = contact_tests.contact

INTERNAL_TOKEN = contact_tests.INTERNAL_TOKEN
_operator = contact_tests._operator

pytestmark = pytest.mark.integration

PATH = "/api/internal/website-changes"


def _report(**overrides):
    report = {
        "vnb_name": "Netz Beispiel AG",
        "page_url": "https://netz.example.ch/leg",
        "observed_at": "2026-12-10T06:00:00+01:00",
        "content_fingerprint": "sha256:" + "a1" * 32,
        "summary": "Der Abschnitt zur LEG-Anmeldung nennt neu ein Online-Portal.",
    }
    report.update(overrides)
    return {key: value for key, value in report.items() if value is not None}


def _post(client, payload, token=INTERNAL_TOKEN):
    headers = {"X-Internal-Token": token} if token is not None else {}
    return client.post(PATH, json=payload, headers=headers)


def _facts(db):
    with db.get_connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT * FROM vnb_process_facts ORDER BY fact_id")
        return [dict(row) for row in cur.fetchall()]


def _seed_fact(entry_id):
    directory_store.record_fact(
        entry_id,
        {
            "kind": "filing_channel",
            "value": "email",
            "source_kind": "admin_note",
            "source_url": None,
            "source_note": "Telefonisch bestätigt.",
            "source_case_id": None,
            "observed_on": date(2026, 11, 1),
            "verification_status": "confirmed_by_vnb",
        },
        recorded_by="test",
    )


def test_a_report_without_the_internal_token_creates_nothing(contact):
    client = contact.web.test_client()

    assert _post(client, _report(), token=None).status_code == 403
    assert _post(client, _report(), token="wrong").status_code == 403
    assert contact_case.list_cases() == []


def test_a_valid_report_opens_one_website_change_case(contact):
    entry_id = directory_store.create_entry("Netz Beispiel AG", None, created_by="t")
    _seed_fact(entry_id)
    facts_before = _facts(contact.db)
    client = contact.web.test_client()

    response = _post(client, _report(entry_id=entry_id))

    assert response.status_code == 201
    body = response.get_json()
    assert body["created"] is True
    (case,) = contact_case.list_cases()
    assert body["reference"] == case["reference"]
    assert case["topic"] == "website_change"
    assert case["status"] == "open"
    assert case["submitter_email"] == ""
    assert case["fields"] == {
        "vnb_name": "Netz Beispiel AG",
        "page_url": "https://netz.example.ch/leg",
        "observed_at": "2026-12-10T05:00:00+00:00",
        "content_fingerprint": "sha256:" + "a1" * 32,
        "entry_id": entry_id,
    }
    (message,) = contact_case.list_messages(case["id"])
    assert message["body"].startswith("Der Abschnitt zur LEG-Anmeldung")
    assert contact.sender.sent == []
    assert contact.sender.replies == []
    assert len(facts_before) == 1
    assert _facts(contact.db) == facts_before

    operator, _csrf = _operator(contact.web)
    page = operator.get(f"/admin/contact-cases/{case['id']}").text
    assert 'id="body"' not in page
    assert 'href="https://netz.example.ch/leg"' in page
    assert f'href="/admin/vnb-process-directory/{entry_id}"' in page


def test_the_same_page_and_fingerprint_opens_no_second_case(contact):
    client = contact.web.test_client()
    first = _post(client, _report())

    again = _post(client, _report(summary="Anders formuliert."))
    changed = _post(client, _report(content_fingerprint="sha256:" + "b2" * 32))
    other_page = _post(client, _report(page_url="https://netz.example.ch/leg-2"))

    assert first.status_code == 201
    assert again.status_code == 200
    assert again.get_json() == {
        "ok": True,
        "created": False,
        "reference": first.get_json()["reference"],
    }
    assert changed.status_code == 201
    assert other_page.status_code == 201
    assert len(contact_case.list_cases()) == 3


@pytest.mark.parametrize(
    ("overrides", "field"),
    [
        ({"vnb_name": ""}, "vnb_name"),
        ({"vnb_name": "x" * 201}, "vnb_name"),
        ({"page_url": "ftp://netz.example.ch/leg"}, "page_url"),
        ({"page_url": "https://user@netz.example.ch/leg"}, "page_url"),
        ({"page_url": None}, "page_url"),
        ({"page_url": "https://netz.example.ch:abc/leg"}, "page_url"),
        ({"page_url": "https://netz.example.ch:65536/leg"}, "page_url"),
        ({"page_url": "https://netz.example.ch/leg\ud800"}, "page_url"),
        ({"observed_at": "0001-01-01T00:00:00+01:00"}, "observed_at"),
        ({"observed_at": "2026-12-10T06:00:00+00:99"}, "observed_at"),
        ({"page_url": "https://%/portal"}, "page_url"),
        ({"page_url": "https://netz_beispiel.ch/portal"}, "page_url"),
        ({"summary": "Neu \ud800"}, "summary"),
        ({"observed_at": "2026-12-10"}, "observed_at"),
        ({"observed_at": "2026-12-10T06:00:00"}, "observed_at"),
        ({"observed_at": "2999-01-01T00:00:00+00:00"}, "observed_at"),
        ({"content_fingerprint": "not a fingerprint!"}, "content_fingerprint"),
        ({"content_fingerprint": 12}, "content_fingerprint"),
        ({"summary": ""}, "summary"),
        ({"summary": "x" * 2001}, "summary"),
        ({"entry_id": "3"}, "entry_id"),
        ({"entry_id": True}, "entry_id"),
        ({"extra": "field"}, "extra"),
    ],
)
def test_a_malformed_report_is_rejected_with_its_field(contact, overrides, field):
    response = _post(contact.web.test_client(), _report(**overrides))

    assert response.status_code == 400
    assert response.get_json() == {"error": "invalid_report", "field": field}
    assert contact_case.list_cases() == []


def test_a_report_that_is_not_an_object_is_rejected(contact):
    client = contact.web.test_client()
    response = client.post(
        PATH,
        data="[]",
        headers={"X-Internal-Token": INTERNAL_TOKEN},
        content_type="application/json",
    )

    assert response.status_code == 400
    assert contact_case.list_cases() == []


def test_an_unknown_entry_is_rejected(contact):
    response = _post(contact.web.test_client(), _report(entry_id=999999))

    assert response.status_code == 400
    assert response.get_json()["error"] == "unknown_entry"
    assert contact_case.list_cases() == []


@pytest.mark.parametrize(
    "overrides",
    [
        {"summary": "Kontakt neu: anmeldung@netz.example.ch"},
        {"summary": "Fragen unter 044 123 45 67."},
        {"summary": "Telefon +41 44 123 45 67"},
        {"summary": "Telefon (044) 123 45 67"},
        {"page_url": "https://netz.example.ch/leg?tel=%2B41441234567"},
        {"page_url": "https://netz.example.ch/leg#tel:0441234567"},
        {"summary": "Telefon +41 (0)44 123 45 67"},
        {"summary": "Telefon 079 123 45 67"},
        {"page_url": "https://netz.example.ch/tel/%2B41441234567"},
        {"page_url": "https://netz.example.ch/tel/0441234567"},
        {"page_url": "https://netz.example.ch/leg?tel=044+123+45+67"},
        {"content_fingerprint": "+41441234567"},
        {"summary": "Zentrale 044 123 45 67 / 043 222 33 44"},
        {"summary": "Zentrale 044 123 45 67 043 222 33 44"},
        {"summary": "Telefon +41.44.123.45.67"},
        {"summary": "Neu per WhatsApp: https://wa.me/41441234567"},
        {"summary": "Anschlussfragen: 044 123 23.45 – 11.30 Uhr (Schalterschluss)."},
        {"summary": "Anschlussfragen: 044 123 23.45 Uhr."},
        {"summary": "Anrufen: tel:+41441234567"},
        {"page_url": "https://wa.me/41441234567"},
        {"page_url": "https://api.whatsapp.com/send?phone=41441234567"},
        {"page_url": "https://netz.example.ch/kontakt?phone=41441234567"},
        {"summary": "Telefon 044\u00a0123\u00a045\u00a067"},
        {"summary": "Telefon 044\u202f123\u202f45\u202f67"},
        {"summary": "Telefon 044\u2011123\u201145\u201167"},
        {"summary": "Telefon +41\u200b44\u200b123\u200b45\u200b67"},
        {"page_url": "https://netz.example.ch/leg?tel=044%C2%A0123%C2%A045%C2%A067"},
        {"page_url": "https://netz.example.ch/leg?tel=+41441234567"},
        {"vnb_name": "Netz AG, Tel. 0041 44 123 45 67"},
        {"page_url": "https://netz.example.ch/leg?mail=anmeldung@netz.example.ch"},
    ],
)
def test_a_report_with_personal_data_is_rejected(contact, overrides):
    response = _post(contact.web.test_client(), _report(**overrides))

    assert response.status_code == 422
    assert response.get_json()["error"] == "personal_data"
    assert contact_case.list_cases() == []


@pytest.mark.parametrize(
    "overrides",
    [
        {"summary": "Stand 2026-12-10 10:30, Version 20261210103000."},
        {"summary": "Gültig ab 01.12.2026 10:30 bis 31.12.2026 23:59:59."},
        {"summary": "Gültig ab 2026-12-10T06:00:00+01:00, Version 0.2.7."},
        {"page_url": "https://netz.example.ch/docs/0441234567.pdf"},
        {"page_url": "https://netz.example.ch/leg?document=0441234#567"},
        {"page_url": "https://xn--bcher-kva.example.ch/leg"},
        {"page_url": "https://netz.example.ch./leg"},
        {"page_url": "https://[2001:db8::1]/leg"},
        {"summary": "Abschnitt 4.2.1, Seite 12 von 30, Tarif 2026."},
        {"summary": "Schalter 08.00–11.30 / 13.30–17.00 Uhr, Sa 9.00 Uhr."},
        {"page_url": "https://netz.example.ch/leg?number=12"},
        {"page_url": "https://netz.example.ch/leg?number=CHE-123.456.789"},
        {"content_fingerprint": "sha256:" + "0123456789abcdef" * 4},
    ],
)
def test_dates_documents_and_fingerprints_are_not_mistaken_for_phone_numbers(
    contact, overrides
):
    response = _post(contact.web.test_client(), _report(**overrides))

    assert response.status_code == 201


def test_the_case_list_filters_and_links_website_changes(contact):
    entry_id = directory_store.create_entry("Netz Beispiel AG", None, created_by="t")
    client = contact.web.test_client()
    assert _post(client, _report(entry_id=entry_id)).status_code == 201
    contact_tests._submit(contact.web.test_client())
    operator, _csrf = _operator(contact.web)

    page = operator.get("/admin/contact-cases?topic=website_change").text

    assert '<option value="website_change" selected>' in page
    assert page.count('href="/admin/contact-cases/') == 1
    assert 'rel="noopener noreferrer">Netz Beispiel AG</a>' in page
    assert 'href="https://netz.example.ch/leg"' in page
    assert f'href="/admin/vnb-process-directory/{entry_id}"' in page
    assert "Website-Änderung" in page


def test_a_website_change_is_applied_like_any_other_case(contact):
    entry_id = directory_store.create_entry("Netz Beispiel AG", None, created_by="t")
    response = _post(contact.web.test_client(), _report(entry_id=entry_id))
    (case,) = contact_case.list_cases()
    operator, csrf = _operator(contact.web)

    applied = operator.post(
        f"/admin/contact-cases/{case['id']}/facts",
        data={
            "entry_id": str(entry_id),
            "kind": "filing_channel",
            "value": "portal",
            "observed_on": "2026-12-10",
            "verification_status": "unverified",
            "csrf_token": csrf,
        },
    )

    assert response.status_code == 201
    assert applied.status_code == 303
    (fact,) = directory_store.get_entry(entry_id)["facts"]
    assert fact["source_case_id"] == str(case["id"])


def test_reports_do_not_exist_without_agentmail_sending(contact):
    import agentmail_sender

    contact.web.extensions[agentmail_sender.EXTENSION] = None

    assert _post(contact.web.test_client(), _report()).status_code == 404
    assert contact_case.list_cases() == []


def test_a_report_whose_earlier_case_was_purged_opens_a_new_one(contact):
    import datetime

    client = contact.web.test_client()
    first = _post(client, _report()).get_json()
    (case,) = contact_case.list_cases()
    with contact.db.get_connection() as conn, conn.cursor() as cur:
        cur.execute(
            """
            UPDATE contact_cases
            SET status = 'closed', closed_at = '2024-01-01T00:00:00+00:00'
            WHERE id = %s
            """,
            (case["id"],),
        )
    now = datetime.datetime(2026, 12, 13, tzinfo=datetime.UTC)
    assert contact_case.purge_closed_cases(now=now)["cases_deleted"] == 1

    again = _post(client, _report())

    assert again.status_code == 201
    assert again.get_json()["created"] is True
    assert again.get_json()["reference"] != first["reference"]
    (reopened,) = contact_case.list_cases()
    assert reopened["id"] != case["id"]


def test_the_entry_check_runs_before_a_case_without_http(contact):
    import website_changes

    with pytest.raises(website_changes.InvalidReport) as refused:
        website_changes.accept(_report(entry_id=999999))

    assert (refused.value.error, refused.value.field) == ("unknown_entry", "entry_id")
    entry_id = directory_store.create_entry("Netz Beispiel AG", None, created_by="t")
    new = website_changes.accept(_report(entry_id=entry_id))
    assert new.topic == "website_change"
    assert new.fields["entry_id"] == entry_id
    assert new.message.startswith("Der Abschnitt zur LEG-Anmeldung")
    assert contact_case.list_cases() == []


@pytest.mark.parametrize("source", ["topic_form", "website_change"])
def test_each_endpoint_opens_its_case_through_the_shared_operation(
    contact, monkeypatch, source
):
    import contact_cases

    calls = []
    real = contact_cases.open_case

    def spy(new):
        calls.append(new)
        return real(new)

    monkeypatch.setattr(contact_cases, "open_case", spy)
    client = contact.web.test_client()
    if source == "topic_form":
        assert contact_tests._submit(client).status_code == 200
    else:
        assert _post(client, _report()).status_code == 201

    (opened,) = calls
    (case,) = contact_case.list_cases()
    assert case["form_nonce"] == opened.idempotency_key
