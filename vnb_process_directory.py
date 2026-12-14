# SPDX-License-Identifier: AGPL-3.0-or-later
"""The VNB process directory vocabulary and admin form validation.

A VNB process entry records how one VNB runs LEG registration. Each fact kind
is a closed choice or a short text, and each fact version names its source,
observation date and verification status. Only OpenLEG admin pages use this.
"""

from dataclasses import dataclass
from datetime import date
from urllib.parse import urlsplit

from translation_markers import gettext_noop

YES_NO = (("yes", gettext_noop("Ja")), ("no", gettext_noop("Nein")))


@dataclass(frozen=True)
class FactKind:
    label: str
    choices: tuple = ()
    url: bool = False


FACT_KINDS = {
    "filing_channel": FactKind(
        gettext_noop("Einreichungskanal"),
        (
            ("portal", gettext_noop("Portal")),
            ("email", gettext_noop("E-Mail")),
            ("pdf", gettext_noop("PDF")),
            ("api", gettext_noop("API")),
        ),
    ),
    "digital_filing_accepted": FactKind(
        gettext_noop("Digitale Einreichung akzeptiert"), YES_NO
    ),
    "digital_signature_accepted": FactKind(
        gettext_noop("Digitale Signatur akzeptiert"), YES_NO
    ),
    "sdat_capability": FactKind(gettext_noop("SDAT-fähig"), YES_NO),
    "sdat_channel": FactKind(gettext_noop("SDAT-Kanal")),
    "shared_portal": FactKind(gettext_noop("Gemeinsames Portal")),
    "contact_page": FactKind(gettext_noop("Kontaktseite"), url=True),
}

VERIFICATION_STATUSES = {
    "unverified": gettext_noop("Nicht verifiziert"),
    "confirmed_by_vnb": gettext_noop("Vom VNB bestätigt"),
    "outdated": gettext_noop("Veraltet"),
}

# A contact case source is not offered in the entry form: an admin applies a
# fact from the case page, which names that case as the source.
SOURCE_KINDS = {
    "url": gettext_noop("URL"),
    "admin_note": gettext_noop("Admin-Notiz"),
    "contact_case": gettext_noop("Kontaktfall"),
}
FORM_SOURCE_KINDS = ("url", "admin_note")

NAME_MAX = 200
VALUE_MAX = 500
URL_MAX = 500
NOTE_MAX = 2000
COMMUNITY_ID_MAX = 64


class InvalidInput(ValueError):
    """The submitted form cannot be stored; the message is a msgid."""


def _text(form, name, limit, *, required=True):
    value = " ".join((form.get(name) or "").split())
    if not value:
        if required:
            raise InvalidInput(gettext_noop("Bitte füllen Sie alle Pflichtfelder aus."))
        return None
    if len(value) > limit:
        raise InvalidInput(gettext_noop("Eine Eingabe ist zu lang."))
    return value


def _web_url(value):
    try:
        parts = urlsplit(value)
        valid = parts.scheme in ("http", "https") and bool(parts.hostname)
        parts.port  # noqa: B018 - raises ValueError for a malformed port
    except ValueError:
        valid = False
    if not valid:
        raise InvalidInput(
            gettext_noop("Bitte geben Sie eine Adresse mit http:// oder https:// an.")
        )
    return value


def parse_entry(form):
    """Return (vnb_name, elcom_operator_name) from an entry form."""
    return (
        _text(form, "vnb_name", NAME_MAX),
        _text(form, "elcom_operator_name", NAME_MAX, required=False),
    )


def parse_fact(form, *, today, case_id=None):
    """Return the fact fields for ``store.vnb_process_directory.record_fact``.

    With ``case_id`` the source is that contact case, whatever the form says.
    """
    kind = FACT_KINDS.get(form.get("kind", ""))
    status = form.get("verification_status", "")
    source_kind = "contact_case" if case_id is not None else form.get("source_kind", "")
    if (
        kind is None
        or status not in VERIFICATION_STATUSES
        or (case_id is None and source_kind not in FORM_SOURCE_KINDS)
    ):
        raise InvalidInput(gettext_noop("Bitte wählen Sie gültige Werte aus."))
    value = _text(form, "value", VALUE_MAX)
    if kind.choices and value not in dict(kind.choices):
        raise InvalidInput(gettext_noop("Bitte wählen Sie gültige Werte aus."))
    if kind.url:
        _web_url(value)
    try:
        observed_on = date.fromisoformat(form.get("observed_on", ""))
    except ValueError:
        raise InvalidInput(gettext_noop("Bitte geben Sie ein gültiges Datum an."))
    if observed_on > today:
        raise InvalidInput(gettext_noop("Das Beobachtungsdatum liegt in der Zukunft."))
    fact = {
        "kind": form["kind"],
        "value": value,
        "observed_on": observed_on,
        "verification_status": status,
        "source_kind": source_kind,
    }
    if case_id is not None:
        fact["source_case_id"] = str(case_id)
    elif source_kind == "url":
        fact["source_url"] = _web_url(_text(form, "source_url", URL_MAX))
    else:
        fact["source_note"] = _text(form, "source_note", NOTE_MAX)
    return fact


# vnb_process_entries.entry_id is a PostgreSQL INTEGER.
ENTRY_ID_MAX = 2**31 - 1


def parse_entry_id(form):
    """The VNB process entry a case fact goes to."""
    value = form.get("entry_id", "")
    if not (value.isascii() and value.isdigit() and len(value) <= 10):
        raise InvalidInput(gettext_noop("Bitte wählen Sie gültige Werte aus."))
    entry_id = int(value)
    if not 0 < entry_id <= ENTRY_ID_MAX:
        raise InvalidInput(gettext_noop("Bitte wählen Sie gültige Werte aus."))
    return entry_id


def parse_community_id(form):
    return _text(form, "community_id", COMMUNITY_ID_MAX)


def shown_fact(fact):
    """A stored fact version with what every page shows for it.

    ``label`` and ``status_label`` are msgids. ``display_value`` is a msgid
    when ``value_is_msgid`` is true and otherwise the stored text, so free text
    that equals a choice label stays untranslated. So does a stored value of
    a choice kind that matches no choice, since the database does not check
    values against the vocabulary.
    """
    kind = FACT_KINDS[fact["kind"]]
    choices = dict(kind.choices)
    return {
        **fact,
        "label": kind.label,
        "display_value": choices.get(fact["value"], fact["value"]),
        "value_is_msgid": fact["value"] in choices,
        "status_label": VERIFICATION_STATUSES[fact["verification_status"]],
    }


def current_facts(facts):
    """Every fact kind in vocabulary order with its shown versions, newest first."""
    return [
        {
            "kind": kind,
            "label": spec.label,
            "versions": [shown_fact(fact) for fact in facts if fact["kind"] == kind],
        }
        for kind, spec in FACT_KINDS.items()
    ]
