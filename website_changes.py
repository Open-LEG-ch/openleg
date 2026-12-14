# SPDX-License-Identifier: AGPL-3.0-or-later
"""Website change reports from the VNB website monitor (#1186).

The monitor posts one report per changed VNB page to an internal endpoint.
Each report opens a contact case with the internal ``website_change`` topic,
so an admin reviews it like any other case and may apply a fact from it.
A report writes no directory fact on its own.

Reports carry no personal data: a field that looks like an email address or
a phone number is refused instead of being stored. The same page and content
fingerprint open one case; the monitor may resend a report safely.

This module only parses and validates reports. ``contact_cases.open_case``
opens the case and handles the resend.
"""

import datetime
import hashlib
import ipaddress
import itertools
import re
from urllib.parse import parse_qsl, unquote, urlsplit

import contact_cases
import database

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
# Emails are found per token, split on "@" without backtracking, so the check
# stays linear on hostile input.
# Quotes stay inside a token so a quoted local part ("kontakt"@…) counts.
_TOKEN = re.compile(r"[^\s<>()\[\],;:]+")
# A top-level domain of two letters in any script (.ch, .рф).
_DOMAIN = re.compile(r"[^.@]\.[^\W\d_]{2}")
# Dates and times are removed before looking for phone numbers, so that
# "01.12.2026 10:30" or an ISO time is not read as one.
_DOTTED_TIME = r"(?:[01]?\d|2[0-3])\.[0-5]\d"
# A "+" or digit right before it means the text is part of a number such as
# +41.44.123.45.67, not a date.
_DATE_OR_TIME = re.compile(
    r"(?<![+\d.])(?:"
    r"\d{4}-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12]\d|3[01])(?=\b|T)"
    r"|(?:0?[1-9]|[12]\d|3[01])\.(?:0?[1-9]|1[0-2])\.(?:\d{4}|\d{2})\b"
    r"|(?:[01]?\d|2[0-3]):[0-5]\d(?::[0-5]\d)?\b"
    # Opening hours with dotted times: "08.00-11.30", "8.00 Uhr". Not right
    # after a digit group, where "23.45" may end "044 123 23.45".
    rf"|(?<!\d\s){_DOTTED_TIME}\s*-\s*{_DOTTED_TIME}(?![\d.])"
    rf"|(?<!\d\s){_DOTTED_TIME}(?=\s*(?:Uhr|h)\b))"
)
# A run of digits with the separators people write phone numbers with:
# 044 123 45 67, (044) 123 45 67, +41 (0)44 123 45 67, 0041 44 123 45 67.
# A run may hold several numbers ("044 123 45 67 / 043 222 33 44"), so each
# stretch of up to _MAX_GROUPS digit groups inside it is judged on its own.
# Matched possessively; the boundaries are checked in _digit_runs.
_DIGIT_RUN = re.compile(r"[+(]?\d[\d ()./-]*+")
_SEPARATORS = " ()./-"
_GROUP = re.compile(r"\d+")
_AREA_CODE = re.compile(r"\(\d{2,4}\)")
# North American numbers without brackets: 212-555-1234, 212.555.1234.
_NANP = re.compile(r"\d{3}([-. ])\d{3}\1\d{4}")
# Web pages often write numbers with non-breaking or thin spaces, zero-width
# characters and typographic hyphens; read them as plain separators.
_SPACE_LIKE = re.compile(r"[\s\u200b-\u200d\u2060\ufeff]")
_DASH_LIKE = re.compile(r"[\u2010-\u2015\u2212\ufe58\ufe63\uff0d]")
_MAX_GROUPS = 8
_TEL_SEGMENTS = {"tel", "phone", "telefon", "telephone", "telefono", "fax"}
# Query fields that name a phone number, and links that carry one as bare
# digits in international form (WhatsApp writes 41441234567 without "+").
_TEL_FIELDS = _TEL_SEGMENTS | {"mobile", "mobil", "natel", "whatsapp", "number"}
_PHONE_LINK = re.compile(
    r"(?:\bwa\.me/|[?&]phone=|\b(?:tel|callto|sms):)"
    r"\s*\+?\d(?:[ ./()-]?\d){7,14}",
    re.IGNORECASE,
)
_PHONE_HOSTS = {"wa.me", "api.whatsapp.com", "whatsapp.com", "www.whatsapp.com"}
_LONG_DIGITS = re.compile(r"\d(?:[ ./()-]?\d){8,14}")
# A phone-named query field counts when its whole value is a number, so that
# ?number=CHE-123.456.789 (a company UID) stays allowed.
_FIELD_PHONE = re.compile(r"\+?\(?\d(?:[ ./()-]?\d){8,14}")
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
    if ":" in host:
        try:
            ipaddress.IPv6Address(host)
        except ValueError:
            return False
        return True
    # A fully qualified name may end with the root dot.
    host = host.removesuffix(".")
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


def _is_phone(run, *, international_only=False, formatted_only=False):
    digits = re.sub(r"\D", "", run)
    if run.startswith("+"):
        return 9 <= len(digits) <= 15
    if digits.startswith("00"):
        return 9 <= len(digits) - 2 <= 15
    if international_only or (formatted_only and digits == run):
        return False
    # A bracketed area code marks a national number without a trunk zero,
    # such as (212) 555-1234.
    if _AREA_CODE.match(run):
        return 10 <= len(digits) <= 12
    if _NANP.fullmatch(run):
        return True
    return digits.startswith("0") and 10 <= len(digits) <= 12


def _run_holds_phone(run, **kinds):
    groups = list(_GROUP.finditer(run))
    for i, first in enumerate(groups):
        start = first.start()
        # Keep a "+" or "(" written right before the group.
        while start > 0 and run[start - 1] in "+(":
            start -= 1
        for last in groups[i : i + _MAX_GROUPS]:
            candidate = run[start : last.end()]
            if _is_phone(candidate, **kinds):
                return True
    return False


def _has_email(text):
    for token in _TOKEN.findall(text):
        parts = token.split("@")
        for local, domain in itertools.pairwise(parts):
            if local and _DOMAIN.search(domain):
                return True
    return False


def _digit_runs(text):
    """Digit runs not glued to a word or a "+" on either side."""
    for match in _DIGIT_RUN.finditer(text):
        start, run = match.start(), match.group().rstrip(_SEPARATORS)
        end = start + len(run)
        if start and (text[start - 1].isalnum() or text[start - 1] in "_+"):
            continue
        if end < len(text) and (text[end].isalnum() or text[end] == "_"):
            continue
        yield run


def _phone_numbers(text, **kinds):
    text = _DASH_LIKE.sub("-", _SPACE_LIKE.sub(" ", text))
    text = _DATE_OR_TIME.sub(" ", text)
    return any(_run_holds_phone(run, **kinds) for run in _digit_runs(text))


def contains_personal_data(text):
    return _has_email(text) or bool(_PHONE_LINK.search(text)) or _phone_numbers(text)


def _url_holds_personal_data(url):
    if _has_email(unquote(url)) or _PHONE_LINK.search(unquote(url)):
        return True
    parts = urlsplit(url)
    if (parts.hostname or "").removesuffix(".") in _PHONE_HOSTS and (
        _LONG_DIGITS.search(unquote(f"{parts.path} {parts.query}"))
    ):
        return True
    # Read the query both as form data ("+" is a space) and literally ("+" is
    # the international prefix).
    pairs = parse_qsl(parts.query, keep_blank_values=True)
    literal = [
        unquote(text) for item in parts.query.split("&") for text in item.split("=", 1)
    ]
    if any(contains_personal_data(text) for pair in pairs for text in pair):
        return True
    if any(contains_personal_data(text) for text in literal):
        return True
    if any(
        key.lower() in _TEL_FIELDS and _FIELD_PHONE.fullmatch(value.strip())
        for key, value in pairs
    ):
        return True
    if contains_personal_data(unquote(parts.fragment)):
        return True
    # Paths often hold long digit runs (document numbers), so a bare national
    # digit run in a path segment is allowed. An international number, a
    # national one written with separators (044-123-45-67) and any number
    # after a segment such as /tel/ count.
    segments = [unquote(segment) for segment in parts.path.split("/")]
    # An international number may also be spread over segments: /+41/44/123.
    if _phone_numbers(" ".join(segments), international_only=True):
        return True
    for before, segment in zip(["", *segments], segments, strict=False):
        if before.lower() in _TEL_SEGMENTS and (
            contains_personal_data(segment) or _FIELD_PHONE.fullmatch(segment.strip())
        ):
            return True
        if _phone_numbers(segment, formatted_only=True):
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


def _idempotency_key(report):
    digest = hashlib.sha256(
        f"{report['page_url']}\n{report['content_fingerprint']}".encode()
    ).hexdigest()
    return f"website-change:{digest}"


def accept(payload, *, now=None):
    """The case a valid report opens, or InvalidReport naming the bad field.

    A named directory entry must exist. The check tells the monitor nothing
    else about the directory; a storage outage raises psycopg2.Error.
    """
    report = parse(payload, now=now)
    entry_id = report["entry_id"]
    if entry_id is not None and not database.vnb_process_entry_exists(entry_id):
        raise InvalidReport("unknown_entry", "entry_id")
    fields = {
        name: report[name]
        for name in ("vnb_name", "page_url", "observed_at", "content_fingerprint")
    }
    if entry_id is not None:
        fields["entry_id"] = entry_id
    return contact_cases.NewCase(
        topic=contact_cases.WEBSITE_CHANGE,
        submitter_name=SUBMITTER_NAME,
        submitter_email="",
        locale=LOCALE,
        fields=fields,
        message=report["summary"],
        idempotency_key=_idempotency_key(report),
    )
