# SPDX-License-Identifier: AGPL-3.0-or-later
"""Website change reports from the VNB website monitor (#1186).

The monitor posts one report per changed VNB page to an internal endpoint.
Each report opens a contact case with the internal ``website_change`` topic,
so an admin reviews it like any other case and may apply a fact from it.
A report writes no directory fact on its own.

Reports carry no personal data: a field that looks like an email address or
a phone number is refused instead of being stored. The same page and content
fingerprint open one case; the monitor may resend a report safely.
"""

import datetime
import hashlib
import re
from urllib.parse import unquote, urlsplit

import contact_cases
from store import contact_case

VNB_NAME_MAX = 200
PAGE_URL_MAX = 500
SUMMARY_MAX = 2000
# Directory entry ids are PostgreSQL INTEGERs.
ENTRY_ID_MAX = 2**31 - 1
# Monitor clocks may run slightly ahead of ours.
CLOCK_SKEW = datetime.timedelta(minutes=5)
SUBMITTER_NAME = "Website-Monitor"
LOCALE = "de_CH"
REQUIRED = ("vnb_name", "page_url", "observed_at", "content_fingerprint", "summary")
OPTIONAL = ("entry_id",)
_FINGERPRINT = re.compile(r"[A-Za-z0-9:_+/=.-]{8,128}")
# Control characters and lone UTF-16 surrogates, which JSON can carry but
# PostgreSQL text cannot store.
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f\ud800-\udfff]")
_EMAIL = re.compile(r"[^\s@<>()\[\],;:\"']+@[^\s@<>()\[\],;:\"']+\.[A-Za-z]{2,}")
# Swiss numbers (044 123 45 67, (044) 123 45 67, 079 123 45 67) and
# international ones (+41 44 123 45 67, 0041 44 ...). Dates and version
# numbers do not start with 0 or + followed by at least nine digits.
_PHONE = re.compile(
    r"(?<![\w+])(?:(?:\+|00)\d{2}(?:[ ./-]?\d){7,12}"
    r"|(?:\(0\d{1,2}\)|0\d{1,2})(?:[ ./-]?\d){7,10})(?!\w)"
)


class InvalidReport(ValueError):
    def __init__(self, error, field):
        super().__init__(f"{error}: {field}")
        self.error = error
        self.field = field


def _text(report, name, limit):
    value = report[name]
    if not isinstance(value, str):
        raise InvalidReport("invalid_report", name)
    value = value.strip()
    if not value or len(value) > limit or _CONTROL.search(value):
        raise InvalidReport("invalid_report", name)
    return value


def _page_url(report):
    value = _text(report, "page_url", PAGE_URL_MAX)
    try:
        parts = urlsplit(value)
        parts.port  # noqa: B018 - raises ValueError for a bad port
    except ValueError as exc:
        raise InvalidReport("invalid_report", "page_url") from exc
    if (
        parts.scheme not in ("http", "https")
        or not parts.hostname
        or parts.username is not None
        or parts.password is not None
        or any(char.isspace() for char in value)
    ):
        raise InvalidReport("invalid_report", "page_url")
    return value


def _observed_at(report, now):
    value = report["observed_at"]
    if not isinstance(value, str) or "T" not in value:
        raise InvalidReport("invalid_report", "observed_at")
    try:
        observed = datetime.datetime.fromisoformat(value)
    except ValueError as exc:
        raise InvalidReport("invalid_report", "observed_at") from exc
    if observed.tzinfo is None or observed > now + CLOCK_SKEW:
        raise InvalidReport("invalid_report", "observed_at")
    try:
        return observed.astimezone(datetime.UTC).isoformat()
    except OverflowError as exc:
        raise InvalidReport("invalid_report", "observed_at") from exc


def _fingerprint(report):
    value = report["content_fingerprint"]
    if not isinstance(value, str) or not _FINGERPRINT.fullmatch(value):
        raise InvalidReport("invalid_report", "content_fingerprint")
    return value


def _entry_id(report):
    value = report.get("entry_id")
    if value is None:
        return None
    if type(value) is not int or not 0 < value <= ENTRY_ID_MAX:
        raise InvalidReport("invalid_report", "entry_id")
    return value


def contains_personal_data(text):
    return bool(_EMAIL.search(text) or _PHONE.search(text))


def parse(report, *, now=None):
    """The validated report, or InvalidReport naming the first bad field."""
    now = now or datetime.datetime.now(datetime.UTC)
    if not isinstance(report, dict):
        raise InvalidReport("invalid_report", "")
    unknown = sorted(set(report) - set(REQUIRED) - set(OPTIONAL))
    if unknown:
        raise InvalidReport("invalid_report", unknown[0])
    for name in REQUIRED:
        if name not in report:
            raise InvalidReport("invalid_report", name)
    parsed = {
        "vnb_name": _text(report, "vnb_name", VNB_NAME_MAX),
        "page_url": _page_url(report),
        "observed_at": _observed_at(report, now),
        "content_fingerprint": _fingerprint(report),
        "summary": _text(report, "summary", SUMMARY_MAX),
        "entry_id": _entry_id(report),
    }
    for name in ("vnb_name", "summary"):
        if contains_personal_data(parsed[name]):
            raise InvalidReport("personal_data", name)
    url = urlsplit(parsed["page_url"])
    # A path rarely holds contact data but often long digit runs; the query
    # and fragment are where a page would carry a mail or phone parameter.
    if _EMAIL.search(unquote(parsed["page_url"])) or _PHONE.search(
        unquote(f"{url.query} {url.fragment}")
    ):
        raise InvalidReport("personal_data", "page_url")
    return parsed


def _nonce(report):
    digest = hashlib.sha256(
        f"{report['page_url']}\n{report['content_fingerprint']}".encode()
    ).hexdigest()
    return f"website-change:{digest}"


def open_case(report):
    """Open the case for a parsed report; (case, created)."""
    fields = {
        name: report[name]
        for name in ("vnb_name", "page_url", "observed_at", "content_fingerprint")
    }
    if report["entry_id"] is not None:
        fields["entry_id"] = report["entry_id"]
    nonce = _nonce(report)
    # A purge may remove the earlier case between the two statements.
    for _attempt in range(2):
        case = contact_case.create_case(
            topic=contact_cases.WEBSITE_CHANGE,
            submitter_name=SUBMITTER_NAME,
            submitter_email="",
            locale=LOCALE,
            fields=fields,
            message=report["summary"],
            form_nonce=nonce,
        )
        if case is not None:
            return case, True
        existing = contact_case.case_by_nonce(nonce)
        if existing is not None:
            return existing, False
    raise contact_case.ContactCaseStoreError("website change case not saved")
