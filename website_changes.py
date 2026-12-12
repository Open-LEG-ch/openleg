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
from urllib.parse import parse_qsl, unquote, urlsplit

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
# Dates and times are removed before looking for phone numbers, so that
# "01.12.2026 10:30" or an ISO time is not read as one.
_DATE_OR_TIME = re.compile(
    r"\b\d{4}-\d{2}-\d{2}(?=\b|T)|\b\d{1,2}\.\d{1,2}\.\d{2,4}\b"
    r"|\b\d{1,2}:\d{2}(?::\d{2})?\b"
)
# A run of digits with the separators people write phone numbers with:
# 044 123 45 67, (044) 123 45 67, +41 (0)44 123 45 67, 0041 44 123 45 67.
_DIGIT_RUN = re.compile(r"(?<![\w+])[+(]?\d[\d ()./-]*\d(?!\w)")
_TEL_SEGMENTS = {"tel", "phone", "telefon", "telephone", "telefono", "fax"}
_HOST_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_HOST = re.compile(rf"(?:{_HOST_LABEL}\.)*{_HOST_LABEL}")
# ISO 8601 date and time with seconds optional and a valid UTC offset.
_OBSERVED_AT = re.compile(
    r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2}(?:\.\d{1,6})?)?"
    r"(?:Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)"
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
        or not _valid_host(parts.hostname)
        or parts.username is not None
        or parts.password is not None
        or any(char.isspace() for char in value)
    ):
        raise InvalidReport("invalid_report", "page_url")
    return value


def _valid_host(host):
    try:
        ascii_host = host.encode("idna").decode("ascii")
    except UnicodeError:
        return False
    return bool(_HOST.fullmatch(ascii_host))


def _observed_at(report, now):
    value = report["observed_at"]
    if not isinstance(value, str) or not _OBSERVED_AT.fullmatch(value):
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


def _is_phone(run, *, international_only=False):
    digits = re.sub(r"\D", "", run)
    if run.startswith("+"):
        return 9 <= len(digits) <= 15
    if digits.startswith("00"):
        return 9 <= len(digits) - 2 <= 15
    if international_only:
        return False
    return digits.startswith("0") and 10 <= len(digits) <= 12


def _phone_numbers(text, *, international_only=False):
    text = _DATE_OR_TIME.sub(" ", text)
    return any(
        _is_phone(match.group(), international_only=international_only)
        for match in _DIGIT_RUN.finditer(text)
    )


def contains_personal_data(text):
    return bool(_EMAIL.search(text)) or _phone_numbers(text)


def _url_holds_personal_data(url):
    if _EMAIL.search(unquote(url)):
        return True
    parts = urlsplit(url)
    pairs = parse_qsl(parts.query, keep_blank_values=True)
    if any(contains_personal_data(text) for pair in pairs for text in pair):
        return True
    if contains_personal_data(unquote(parts.fragment)):
        return True
    # Paths often hold long digit runs (document numbers), so a path segment
    # counts only in international form or after a segment such as /tel/.
    segments = [unquote(segment) for segment in parts.path.split("/")]
    for before, segment in zip(["", *segments], segments, strict=False):
        if before.lower() in _TEL_SEGMENTS and contains_personal_data(segment):
            return True
        if _phone_numbers(segment, international_only=True):
            return True
    return False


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
    for name in ("vnb_name", "summary", "content_fingerprint"):
        if contains_personal_data(parsed[name]):
            raise InvalidReport("personal_data", name)
    if _url_holds_personal_data(parsed["page_url"]):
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
