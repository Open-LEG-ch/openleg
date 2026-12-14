# SPDX-License-Identifier: AGPL-3.0-or-later
"""How the VNB process directory hands a fact version to a page (#1205)."""

import re
from datetime import date
from pathlib import Path

import vnb_process_directory as directory

ROOT = Path(__file__).resolve().parents[1]

# A choice and a free text that equals a choice label ("Ja"), as each language
# renders them: (label, value, verification status) per fact, in vocabulary
# order. The free text stays as written in every language.
RENDERED_FACTS = {
    "de-CH": [
        ("Einreichungskanal", "Portal", "Vom VNB bestätigt"),
        ("SDAT-Kanal", "Ja", "Nicht verifiziert"),
    ],
    "fr-CH": [
        ("Canal de dépôt", "Portail", "Confirmé par le GRD"),
        ("Canal SDAT", "Ja", "Non vérifié"),
    ],
    "it-CH": [
        ("Canale di inoltro", "Portale", "Confermato dal GRD"),
        ("Canale SDAT", "Ja", "Non verificato"),
    ],
    "en": [
        ("Filing channel", "Portal", "Confirmed by the DSO"),
        ("SDAT channel", "Ja", "Unverified"),
    ],
}
# The form fields that record the facts behind RENDERED_FACTS.
RECORDED_FACTS = (
    {
        "kind": "filing_channel",
        "value": "portal",
        "verification_status": "confirmed_by_vnb",
    },
    {"kind": "sdat_channel", "value": "Ja", "verification_status": "unverified"},
)


def _version(kind, value, status="unverified"):
    return {
        "kind": kind,
        "value": value,
        "verification_status": status,
        "observed_on": date(2026, 11, 2),
        "version": 3,
        "source_kind": "admin_note",
        "source_note": "Telefon",
    }


def test_a_choice_value_comes_as_its_translatable_label():
    shown = directory.shown_fact(_version("sdat_capability", "yes", "confirmed_by_vnb"))

    assert shown["label"] == "SDAT-fähig"
    assert shown["display_value"] == "Ja"
    assert shown["value_is_msgid"] is True
    assert shown["status_label"] == "Vom VNB bestätigt"


def test_free_text_that_equals_a_choice_label_stays_free_text():
    shown = directory.shown_fact(_version("sdat_channel", "Ja"))

    assert shown["display_value"] == "Ja"
    assert shown["value_is_msgid"] is False
    assert shown["status_label"] == "Nicht verifiziert"


def test_only_a_stored_choice_key_comes_as_a_msgid():
    """Every kind, with each choice key, each choice label and plain text."""
    for kind, spec in directory.FACT_KINDS.items():
        choices = dict(spec.choices)
        values = {*choices, *choices.values(), "Ja", "Portal", "Anderes"}
        for value in values:
            shown = directory.shown_fact(_version(kind, value))

            assert shown["value_is_msgid"] is (value in choices), (kind, value)
            assert shown["display_value"] == choices.get(value, value), (kind, value)


def test_a_shown_fact_keeps_the_stored_version():
    stored = _version("contact_page", "https://vnb.example/kontakt")

    shown = directory.shown_fact(stored)

    assert {key: shown[key] for key in stored} == stored
    assert shown["value_is_msgid"] is False


def test_current_facts_lists_every_kind_with_its_shown_versions():
    older = {**_version("filing_channel", "email"), "version": 1}
    newer = {**_version("filing_channel", "portal"), "version": 2}

    groups = directory.current_facts([newer, older])

    assert [group["kind"] for group in groups] == list(directory.FACT_KINDS)
    filing = groups[0]
    assert filing["label"] == "Einreichungskanal"
    assert [fact["display_value"] for fact in filing["versions"]] == [
        "Portal",
        "E-Mail",
    ]
    assert all(group["versions"] == [] for group in groups[1:])


def test_no_page_decides_how_to_render_a_fact():
    # Form option lists may walk FACT_KINDS and VERIFICATION_STATUSES; only the
    # directory module looks a fact up in them.
    lookup = re.compile(r"(FACT_KINDS|VERIFICATION_STATUSES)\[|\bdisplay_value\(")
    readers = {
        str(path.relative_to(ROOT))
        for pattern in ("*.py", "store/*.py", "templates/**/*.html")
        for path in ROOT.glob(pattern)
        if lookup.search(path.read_text(encoding="utf-8"))
    }
    assert readers == {"vnb_process_directory.py"}
