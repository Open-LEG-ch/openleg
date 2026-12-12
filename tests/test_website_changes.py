# SPDX-License-Identifier: AGPL-3.0-or-later
"""The website change personal-data check stays linear on hostile input."""

import time

import pytest

import website_changes

# Far beyond the field limits, so a quadratic scan would take many seconds.
SIZE = 50_000


@pytest.mark.parametrize(
    "text",
    [
        "0" * SIZE + "x",
        "!" * SIZE,
        "!" * SIZE + "@",
        "whatsapp.com/send?!" * (SIZE // 19),
        "a@" * (SIZE // 2),
        "1 " * (SIZE // 2) + "x",
        "tel=+" + " " * SIZE + "x",
    ],
    ids=["zeros", "bangs", "bangs-at", "whatsapp", "ats", "digit-groups", "spaces"],
)
def test_the_check_is_fast_on_hostile_text(text):
    checks = [
        lambda: website_changes.contains_personal_data(text),
        lambda: website_changes._url_holds_personal_data(
            "https://netz.example.ch/?q=" + text
        ),
        lambda: website_changes._url_holds_personal_data(
            "https://netz.example.ch/tel/" + text
        ),
        lambda: website_changes._url_holds_personal_data(
            "https://netz.example.ch/?" + text
        ),
    ]
    for check in checks:
        started = time.perf_counter()
        check()
        assert time.perf_counter() - started < 2


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Kontakt: anmeldung@netz.example.ch", True),
        ("mailto:anmeldung@netz.example.ch?subject=LEG", True),
        ("Preis 5@3.50 Rp.", False),
        ("Telefon 044 123 45 67.", True),
        ("Nummer 0441234567abc", False),
        ("api.whatsapp.com/send?text=Hallo&phone=41441234567", True),
        ("https://wa.me/41441234567", True),
        ("Version 0.2.7 vom 10.12.2026", False),
        ("Kontakt: info@beispiel.рф", True),
        ("Telefon: (212) 555-1234", True),
        ("Ausgabe (2026) 12", False),
        ('Kontakt: "kontakt"@netz.example.ch', True),
        ("Kontakt: 'info'@netz.example.ch", True),
        ('Sie sagten "Hallo" @ Netz', False),
        ("Telefon: 212-555-1234", True),
        ("Telefon: 212.555.1234", True),
        ("Telefon: 212 555 1234", True),
        ("Referenz 2026-555-1234-7", False),
    ],
)
def test_personal_data_examples(text, expected):
    assert website_changes.contains_personal_data(text) is expected


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://netz.example.ch/tel/41441234567", True),
        ("https://netz.example.ch/kontakt/044-123-45-67", True),
        ("https://netz.example.ch/kontakt/044%20123%2045%2067", True),
        ("https://netz.example.ch/docs/0441234567.pdf", False),
        ("https://netz.example.ch/docs/2026-12-10/bericht", False),
        ("https://netz.example.ch/leg", False),
        ("https://netz.example.ch/kontakt/+41/44/123/45/67", True),
        ("https://netz.example.ch/kontakt/0041/44/123/45/67", True),
        ("https://netz.example.ch/archiv/2026/12/10/bericht", False),
    ],
)
def test_url_examples(url, expected):
    assert website_changes._url_holds_personal_data(url) is expected
