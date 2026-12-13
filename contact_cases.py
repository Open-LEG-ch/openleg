# SPDX-License-Identifier: AGPL-3.0-or-later
"""Contact cases: public topic forms, confirmation mail, replies and threading.

A contact case is one submission from a public topic form, or one website
change report, plus the email exchange that follows. Both open their case
through ``open_case``: the source supplies a ``NewCase`` with its content and
idempotency key, and this module handles deduplication. Topics form a closed registry; each declares its form
fields, its German source labels, its reply templates and the mail its cases
take. Internal topics take none, and every mail operation checks that. The case is saved
before any mail goes out, and every outbound message goes through
``agentmail_sender``. A failed confirmation is recorded on the case and can be
resent from the admin case page.

Every admin operation on a case (reply, close, resend the confirmation) goes
through this module. Each checks its own preconditions and returns a
``Result`` whose ``Outcome`` the admin routes translate into a status code and
a message. ``allowed_operations`` says which of them a case allows now; the
case page asks it instead of reading the status itself.

The confirmation never echoes text the submitter wrote, so a form cannot be
used to send arbitrary content to a third party.
"""

import datetime
import enum
import hashlib
import logging
import re
import secrets
import time
from collections import Counter
from dataclasses import dataclass, field
from zoneinfo import ZoneInfo

from flask import current_app, session
from itsdangerous import BadSignature, URLSafeSerializer

import agentmail_event
import agentmail_sender
from email_localization import gettext as recipient_gettext
from i18n import localized_url
from security_extensions import RecipientMailAttempt
from security_utils import validate_email_address
from store import contact_case
from translation_markers import gettext_noop

logger = logging.getLogger(__name__)

MIN_FILL_SECONDS = 4
MAX_FORM_AGE_SECONDS = 2 * 60 * 60
HONEYPOT_FIELD = "website"
TIMING_FIELD = "form_token"
PRIVACY_ANCHOR = "/datenschutz#kontaktformulare"
TEAM_SENDER = "OpenLEG"
_TOKEN_SALT = "contact-case-form"
_SESSION_KEY = "contact_form_key"
_SWISS_TIME = ZoneInfo("Europe/Zurich")
_URL = re.compile(r"https?://[^\s<>\"']{1,490}", re.IGNORECASE)


@dataclass(frozen=True)
class FormField:
    name: str
    label: str
    kind: str = "text"  # text, email, url, date, textarea or choice
    required: bool = True
    max_length: int = 200
    choices: tuple = ()
    hint: str = ""


@dataclass(frozen=True)
class ReplyTemplate:
    """A German source reply; ``%(name)s`` and ``%(reference)s`` are filled in."""

    key: str
    label: str
    body: str


@dataclass(frozen=True)
class Mail:
    """What mail a topic's cases take.

    ``submitter``: the case has a submitter with an email address.
    ``confirmation``: the submitter gets a confirmation that starts the thread.
    ``replies``: the team can reply in that thread.
    """

    submitter: bool
    confirmation: bool
    replies: bool

    def __post_init__(self):
        if (self.confirmation or self.replies) and not self.submitter:
            raise ValueError("mail to a submitter needs a submitter")


# Public topics: a submitter who gets a confirmation and team replies.
SUBMITTER_MAIL = Mail(submitter=True, confirmation=True, replies=True)
# Internal topics: opened by a job, no submitter and no mail.
NO_MAIL = Mail(submitter=False, confirmation=False, replies=False)


# Kinds of links a case field can be shown as on the admin pages.
LINK_URL = "url"
LINK_DIRECTORY_ENTRY = "directory_entry"


@dataclass(frozen=True)
class FieldLink:
    """A case field the admin pages show as a link.

    In the case list the link follows the topic's title, labelled with the
    value of ``label_field`` when the topic gives one.
    """

    field: str
    kind: str  # LINK_URL or LINK_DIRECTORY_ENTRY
    label_field: str = ""


@dataclass(frozen=True)
class Topic:
    key: str
    slug: str
    title: str
    intro: str
    next_step: str
    fields: tuple
    # Every topic declares this; nothing infers it from the case data.
    mail: Mail
    reply_templates: tuple = field(default=())
    field_links: tuple = field(default=())


# Every public topic starts with the submitter and ends with the message.
_NAME = FormField("name", gettext_noop("Ihr Name"))
_EMAIL = FormField("email", gettext_noop("Ihre E-Mail-Adresse"), kind="email")
_FILING_CHANNELS = (
    ("portal", gettext_noop("Über ein Online-Portal")),
    ("email", gettext_noop("Per E-Mail")),
    ("pdf", gettext_noop("Mit einem unterschriebenen PDF")),
    ("api", gettext_noop("Über eine Schnittstelle (API)")),
    ("other", gettext_noop("Anders oder noch nicht festgelegt")),
)
_ORGANISATION_KIND = FormField(
    "organisation_kind",
    gettext_noop("Sie schreiben für"),
    kind="choice",
    choices=(
        ("vnb", gettext_noop("einen Verteilnetzbetreiber")),
        ("leg", gettext_noop("eine LEG")),
    ),
)
_ORGANISATION = FormField(
    "organisation", gettext_noop("Name des Verteilnetzbetreibers oder der LEG")
)
_NO_CUSTOMER_DATA = gettext_noop(
    "Schreiben Sie keine Daten von Kundinnen und Kunden oder Messdaten in dieses Feld."
)

TOPICS = {
    "vnb_process": Topic(
        key="vnb_process",
        slug="vnb-prozess",
        title=gettext_noop("LEG-Prozess beschreiben oder korrigieren"),
        intro=gettext_noop(
            "Sie arbeiten bei einem Verteilnetzbetreiber? Beschreiben Sie, wie "
            "eine LEG bei Ihnen angemeldet wird, oder korrigieren Sie, was "
            "OpenLEG darüber weiss. Wir nutzen Ihre Angaben, damit LEGs in "
            "Ihrem Gebiet die richtigen Schritte gehen."
        ),
        next_step=gettext_noop(
            "Das OpenLEG-Team prüft Ihre Angaben. Wenn wir Fragen haben, "
            "antworten wir in diesem E-Mail-Verlauf."
        ),
        fields=(
            _NAME,
            _EMAIL,
            FormField("vnb_name", gettext_noop("Name des Verteilnetzbetreibers")),
            FormField(
                "filing_channel",
                gettext_noop("Wie reicht eine LEG die Anmeldung ein?"),
                kind="choice",
                choices=_FILING_CHANNELS,
            ),
            FormField(
                "source_url",
                gettext_noop("Link zur Seite mit Ihrem Prozess (optional)"),
                kind="url",
                required=False,
                max_length=500,
            ),
            FormField(
                "message",
                gettext_noop("Wie läuft die Anmeldung einer LEG bei Ihnen ab?"),
                kind="textarea",
                max_length=contact_case.MESSAGE_MAX_CHARS,
                hint=gettext_noop(
                    "Zum Beispiel Unterlagen, Unterschriften, Fristen und "
                    "Ansprechstellen. Schreiben Sie keine Daten von Kundinnen "
                    "und Kunden in dieses Feld."
                ),
            ),
        ),
        mail=SUBMITTER_MAIL,
        reply_templates=(
            ReplyTemplate(
                "question",
                gettext_noop("Rückfrage zum Prozess"),
                gettext_noop(
                    "Guten Tag %(name)s\n\n"
                    "Danke für Ihre Angaben zum LEG-Prozess (Fall %(reference)s). Damit wir den Prozess richtig erfassen, haben wir eine Rückfrage:\n\n[Ihre Frage]"
                    "\n\nFreundliche Grüsse\nOpenLEG-Team"
                ),
            ),
            ReplyTemplate(
                "recorded",
                gettext_noop("Angaben übernommen"),
                gettext_noop(
                    "Guten Tag %(name)s\n\n"
                    "Danke für Ihre Angaben zum LEG-Prozess (Fall %(reference)s). Wir haben sie geprüft und übernommen. LEGs in Ihrem Gebiet erhalten so die richtigen Schritte.\n\nWenn sich Ihr Prozess ändert, antworten Sie einfach auf diese E-Mail."
                    "\n\nFreundliche Grüsse\nOpenLEG-Team"
                ),
            ),
        ),
    ),
    "filing_report": Topic(
        key="filing_report",
        slug="anmeldung-melden",
        title=gettext_noop("Erfahrung mit einer LEG-Anmeldung melden"),
        intro=gettext_noop(
            "Sie haben eine LEG bei Ihrem Verteilnetzbetreiber angemeldet? "
            "Melden Sie uns, wie die Anmeldung gelaufen ist. So weiss die "
            "nächste LEG in diesem Gebiet, was sie erwartet."
        ),
        next_step=gettext_noop(
            "Das OpenLEG-Team prüft Ihre Meldung. Wenn wir Fragen haben, "
            "antworten wir in diesem E-Mail-Verlauf."
        ),
        fields=(
            _NAME,
            _EMAIL,
            FormField("vnb_name", gettext_noop("Name des Verteilnetzbetreibers")),
            FormField(
                "filing_channel",
                gettext_noop("Wie haben Sie die Anmeldung eingereicht?"),
                kind="choice",
                choices=_FILING_CHANNELS,
            ),
            FormField(
                "filed_on",
                gettext_noop("Wann haben Sie die Anmeldung eingereicht?"),
                kind="date",
                max_length=10,
            ),
            FormField(
                "outcome",
                gettext_noop("Wie ist der Stand?"),
                kind="choice",
                choices=(
                    ("accepted", gettext_noop("Akzeptiert")),
                    ("more_requested", gettext_noop("Unterlagen nachgefordert")),
                    ("rejected", gettext_noop("Abgelehnt")),
                    ("waiting", gettext_noop("Noch keine Antwort")),
                ),
            ),
            FormField(
                "message",
                gettext_noop("Wie ist die Anmeldung gelaufen?"),
                kind="textarea",
                max_length=contact_case.MESSAGE_MAX_CHARS,
                hint=_NO_CUSTOMER_DATA,
            ),
        ),
        mail=SUBMITTER_MAIL,
        reply_templates=(
            ReplyTemplate(
                "question",
                gettext_noop("Rückfrage zur Anmeldung"),
                gettext_noop(
                    "Guten Tag %(name)s\n\n"
                    "Danke für Ihre Meldung zur LEG-Anmeldung (Fall %(reference)s). Wir haben eine Rückfrage:\n\n[Ihre Frage]"
                    "\n\nFreundliche Grüsse\nOpenLEG-Team"
                ),
            ),
            ReplyTemplate(
                "thanks",
                gettext_noop("Danke für die Meldung"),
                gettext_noop(
                    "Guten Tag %(name)s\n\n"
                    "Danke für Ihre Meldung zur LEG-Anmeldung (Fall %(reference)s). Ihre Erfahrung hilft der nächsten LEG in diesem Gebiet.\n\nWenn sich am Stand Ihrer Anmeldung etwas ändert, antworten Sie einfach auf diese E-Mail."
                    "\n\nFreundliche Grüsse\nOpenLEG-Team"
                ),
            ),
        ),
    ),
    "sdat_onboarding": Topic(
        key="sdat_onboarding",
        slug="sdat-onboarding",
        title=gettext_noop("Frage zu SDAT und Messdaten stellen"),
        intro=gettext_noop(
            "Sie möchten Messdaten für eine LEG über SDAT austauschen? Stellen "
            "Sie uns Ihre Frage zur Anbindung. Sie kommt direkt zu den Personen, "
            "die bei OpenLEG die Messdaten betreuen."
        ),
        next_step=gettext_noop(
            "Das OpenLEG-Team beantwortet Ihre Frage in diesem E-Mail-Verlauf."
        ),
        fields=(
            _NAME,
            _EMAIL,
            _ORGANISATION_KIND,
            _ORGANISATION,
            FormField(
                "message",
                gettext_noop("Ihre Frage"),
                kind="textarea",
                max_length=contact_case.MESSAGE_MAX_CHARS,
                hint=_NO_CUSTOMER_DATA,
            ),
        ),
        mail=SUBMITTER_MAIL,
        reply_templates=(
            ReplyTemplate(
                "answer",
                gettext_noop("Antwort auf die Frage"),
                gettext_noop(
                    "Guten Tag %(name)s\n\n"
                    "Danke für Ihre Frage zu SDAT und Messdaten (Fall %(reference)s).\n\n[Ihre Antwort]\n\nWenn noch etwas offen ist, antworten Sie einfach auf diese E-Mail."
                    "\n\nFreundliche Grüsse\nOpenLEG-Team"
                ),
            ),
            ReplyTemplate(
                "call",
                gettext_noop("Gespräch vorschlagen"),
                gettext_noop(
                    "Guten Tag %(name)s\n\n"
                    "Danke für Ihre Frage zu SDAT und Messdaten (Fall %(reference)s). Am besten klären wir sie in einem kurzen Gespräch. Passt Ihnen einer dieser Termine?\n\n[Terminvorschläge]"
                    "\n\nFreundliche Grüsse\nOpenLEG-Team"
                ),
            ),
        ),
    ),
    "pilot_partner": Topic(
        key="pilot_partner",
        slug="pilot-anmeldepaket",
        title=gettext_noop("Das offene Anmeldepaket als Pilot testen"),
        intro=gettext_noop(
            "Sie möchten das offene Anmeldepaket von OpenLEG als einer der "
            "Ersten einsetzen? Melden Sie sich als Pilot. Wir besprechen mit "
            "Ihnen die nächsten Schritte."
        ),
        next_step=gettext_noop(
            "Das OpenLEG-Team meldet sich in diesem E-Mail-Verlauf, um den "
            "Pilot mit Ihnen zu besprechen."
        ),
        fields=(
            _NAME,
            _EMAIL,
            _ORGANISATION_KIND,
            _ORGANISATION,
            FormField(
                "message",
                gettext_noop("Was möchten Sie im Pilot testen?"),
                kind="textarea",
                max_length=contact_case.MESSAGE_MAX_CHARS,
                hint=_NO_CUSTOMER_DATA,
            ),
        ),
        mail=SUBMITTER_MAIL,
        reply_templates=(
            ReplyTemplate(
                "call",
                gettext_noop("Gespräch vorschlagen"),
                gettext_noop(
                    "Guten Tag %(name)s\n\n"
                    "Danke für Ihr Interesse am Pilot mit dem offenen Anmeldepaket (Fall %(reference)s). Wir besprechen die nächsten Schritte gerne in einem kurzen Gespräch. Passt Ihnen einer dieser Termine?\n\n[Terminvorschläge]"
                    "\n\nFreundliche Grüsse\nOpenLEG-Team"
                ),
            ),
            ReplyTemplate(
                "question",
                gettext_noop("Rückfrage zum Pilot"),
                gettext_noop(
                    "Guten Tag %(name)s\n\n"
                    "Danke für Ihr Interesse am Pilot mit dem offenen Anmeldepaket (Fall %(reference)s). Damit wir den Pilot planen können, haben wir eine Rückfrage:\n\n[Ihre Frage]"
                    "\n\nFreundliche Grüsse\nOpenLEG-Team"
                ),
            ),
        ),
    ),
}
_BY_SLUG = {topic.slug: topic for topic in TOPICS.values()}

# Topics that only internal jobs open. They have no public form and take no
# mail (see website_changes.py). Another internal topic needs only an entry
# here: the case pages and operations ask the topic's ``mail``.
WEBSITE_CHANGE = "website_change"
INTERNAL_TOPICS = {
    WEBSITE_CHANGE: Topic(
        key=WEBSITE_CHANGE,
        slug="",
        title=gettext_noop("Website-Änderung"),
        intro="",
        next_step="",
        fields=(),
        mail=NO_MAIL,
        field_links=(
            FieldLink("page_url", LINK_URL, label_field="vnb_name"),
            FieldLink("entry_id", LINK_DIRECTORY_ENTRY),
        ),
    ),
}
# Every topic the admin case list can filter by.
ADMIN_TOPICS = {**TOPICS, **INTERNAL_TOPICS}


def enabled():
    """Contact cases exist only where AgentMail sending is configured."""
    return agentmail_sender.current() is not None


def topic_for_slug(slug):
    return _BY_SLUG.get(slug)


def topic_title(key):
    topic = ADMIN_TOPICS.get(key)
    return topic.title if topic else key


def field_links(key):
    """The topic's linked case fields by field name; none for an unknown topic."""
    topic = ADMIN_TOPICS.get(key)
    return {link.field: link for link in topic.field_links} if topic else {}


def topic_mail(key):
    """The mail a topic's cases take; none for a topic the registry lacks."""
    topic = ADMIN_TOPICS.get(key)
    return topic.mail if topic else NO_MAIL


def reply_templates(case):
    """The reply templates of the case's topic; none for a topic without them."""
    topic = TOPICS.get(case["topic"])
    return topic.reply_templates if topic else ()


def render_reply_template(case, key):
    """A template's text in the case's locale, or None for an unknown key."""
    for template in reply_templates(case):
        if template.key == key:
            return recipient_gettext(
                template.body,
                locale=case["locale"],
                name=case["submitter_name"],
                reference=case["reference"],
            )
    return None


_PLACEHOLDER = re.compile(r"\[[^\[\]\n]{1,80}\]")


def unfilled_placeholder(case, text):
    """A template placeholder still left in a reply, or None."""
    # Case data may itself contain a placeholder's text. Allow only the copies
    # carried by template lines that hold the name or reference and still
    # appear unchanged in the reply; a marker anywhere else counts as unfilled.
    values = {"name": case["submitter_name"] or "", "reference": case["reference"]}
    # Whole lines only: a greeting copied into another line is not the greeting.
    reply_lines = Counter(text.split("\n"))
    for template in reply_templates(case):
        bare = recipient_gettext(
            template.body, locale=case["locale"], name="", reference=""
        )
        slots = recipient_gettext(
            template.body, locale=case["locale"], name="\0", reference="\1"
        )
        data_lines = {
            line.replace("\0", values["name"]).replace("\1", values["reference"])
            for line in slots.split("\n")
            if "\0" in line or "\1" in line
        }
        for placeholder in _PLACEHOLDER.findall(bare):
            from_case_data = sum(
                line.count(placeholder) * reply_lines[line] for line in data_lines
            )
            if text.count(placeholder) > from_case_data:
                return placeholder
    return None


# --- Spam protection ---------------------------------------------------------


def _clock():
    return time.time()


def _serializer():
    return URLSafeSerializer(current_app.secret_key, salt=_TOKEN_SALT)


def _session_key():
    """A random key that binds issued form tokens to this browser session."""
    key = session.get(_SESSION_KEY)
    if not isinstance(key, str) or not key:
        key = secrets.token_urlsafe(16)
        session[_SESSION_KEY] = key
    return key


def issue_form_token(filled_for=0.0, nonce=None):
    """Sign the render time, a one-time nonce and the browser session key.

    ``filled_for`` credits fill time already spent on a draft the page
    restores, so its resubmit is not held to the minimum fill time again.
    ``nonce`` carries a restored draft's original nonce, so every renewal of
    one draft can open at most one case.
    """
    return _serializer().dumps(
        {
            "t": _clock(),
            "n": nonce or secrets.token_urlsafe(16),
            "k": _session_key(),
            "f": float(filled_for),
        }
    )


@dataclass(frozen=True)
class _FormToken:
    issued: float
    nonce: str
    bound: bool  # issued to this browser session
    credit: float

    @property
    def age(self):
        return _clock() - self.issued

    @property
    def filled_for(self):
        return self.age + self.credit


def _signed_token(form):
    """The form's signed token, or None.

    None with a filled honeypot or a missing, forged or malformed token.
    """
    if form.get(HONEYPOT_FIELD, ""):
        return None
    try:
        token = _serializer().loads(form.get(TIMING_FIELD, ""))
    except BadSignature:
        return None
    if not isinstance(token, dict):
        return None
    issued, nonce, key = token.get("t"), token.get("n"), token.get("k")
    credit = token.get("f", 0.0)
    for number in (issued, credit):
        if not isinstance(number, int | float) or isinstance(number, bool):
            return None
    if not isinstance(nonce, str) or not nonce or not isinstance(key, str):
        return None
    bound = bool(key) and key == session.get(_SESSION_KEY)
    return _FormToken(float(issued), nonce, bound, max(float(credit), 0.0))


def accepted_form_nonce(form):
    """The token's one-time nonce, or None when the submit cannot open a case.

    It cannot with a filled honeypot, a missing, forged or expired token, a
    token from another browser session, or a fill time under
    ``MIN_FILL_SECONDS``. Saving the nonce with the case makes the token
    single-use.
    """
    token = _signed_token(form)
    if token is None or not token.bound:
        return None
    if token.filled_for < MIN_FILL_SECONDS or token.age > MAX_FORM_AGE_SECONDS:
        return None
    return token.nonce


def draft_nonce(form):
    """The signed token's nonce, kept when a draft's form is renewed."""
    token = _signed_token(form)
    return token.nonce if token else None


def filled_for(form):
    """Seconds the submitter has spent on this draft; 0 without a valid token."""
    token = _signed_token(form)
    return token.filled_for if token else 0.0


def form_needs_renewal(form):
    """True when a real, unused form token can no longer open a case.

    That is a token older than the form allows, or one whose browser session
    has expired in the meantime. The submitter gets the form back with their
    draft instead of the success page. A too-fast fill and a token that
    already opened a case stay silent.
    """
    token = _signed_token(form)
    if token is None or token.filled_for < MIN_FILL_SECONDS:
        return False
    if token.bound and token.age <= MAX_FORM_AGE_SECONDS:
        return False
    return not contact_case.form_nonce_used(token.nonce)


# --- Validation ----------------------------------------------------------------


def _clean(value):
    text = str(value or "").replace("\r\n", "\n").strip()
    return "".join(char for char in text if char.isprintable() or char in "\n\t")


def _past_date(value):
    """An ISO date (as a date input sends it) that is not in the future."""
    try:
        day = datetime.date.fromisoformat(value)
    except ValueError:
        return False
    return value == day.isoformat() and day <= datetime.datetime.now(_SWISS_TIME).date()


def validate(topic, form):
    """Return (values, errors). Errors map a field name to a source message."""
    values, errors = {}, {}
    for spec in topic.fields:
        value = _clean(form.get(spec.name, ""))
        if spec.kind != "textarea":
            value = " ".join(value.split())
        if not value:
            if spec.required:
                errors[spec.name] = gettext_noop("Füllen Sie dieses Feld aus.")
            values[spec.name] = ""
            continue
        if len(value) > spec.max_length:
            errors[spec.name] = gettext_noop("Dieser Text ist zu lang.")
        elif spec.kind == "email":
            valid, normalized, _error = validate_email_address(value)
            if valid:
                value = normalized
            else:
                errors[spec.name] = gettext_noop(
                    "Geben Sie eine gültige E-Mail-Adresse ein."
                )
        elif spec.kind == "url" and not _URL.fullmatch(value):
            errors[spec.name] = gettext_noop(
                "Geben Sie einen Link ein, der mit https:// beginnt."
            )
        elif spec.kind == "date" and not _past_date(value):
            errors[spec.name] = gettext_noop("Geben Sie ein gültiges Datum ein.")
        elif spec.kind == "choice" and value not in dict(spec.choices):
            errors[spec.name] = gettext_noop("Wählen Sie eine der Möglichkeiten.")
        values[spec.name] = value
    return values, errors


@dataclass(frozen=True)
class NewCase:
    """What a source supplies to open a case.

    ``idempotency_key`` opens at most one live case: a public form's token
    nonce, or a website change report's page and fingerprint hash.
    """

    topic: str
    submitter_name: str
    submitter_email: str
    locale: str
    fields: dict
    message: str
    idempotency_key: str


def form_case(topic, values, *, locale, form_nonce):
    """The case a validated public form submission opens."""
    return NewCase(
        topic=topic.key,
        submitter_name=values["name"],
        submitter_email=values["email"],
        locale=locale,
        fields={
            key: value
            for key, value in values.items()
            if key not in ("name", "email", "message")
        },
        message=values["message"],
        idempotency_key=form_nonce,
    )


def open_case(new):
    """Save the case with its message as the first log entry; (case, created).

    A second call with the same idempotency key returns the case the first
    one opened. Once that case is purged, the key opens a new one.
    """
    # The purge may delete the earlier case between the insert and the lookup.
    for _attempt in range(2):
        case = contact_case.create_case(
            topic=new.topic,
            submitter_name=new.submitter_name,
            submitter_email=new.submitter_email,
            locale=new.locale,
            fields=new.fields,
            message=new.message,
            form_nonce=new.idempotency_key,
        )
        if case is not None:
            return case, True
        existing = contact_case.case_by_nonce(new.idempotency_key)
        if existing is not None:
            return existing, False
    raise contact_case.ContactCaseStoreError("contact case not saved")


# --- Outbound mail -------------------------------------------------------------


def confirmation_message(case):
    """Subject and body built only from OpenLEG text and the case reference."""
    locale = case["locale"]
    topic = TOPICS[case["topic"]]
    privacy_url = localized_url(
        current_app.config["APP_BASE_URL"].rstrip("/") + PRIVACY_ANCHOR, locale
    )
    subject = recipient_gettext(
        "Ihre Meldung an OpenLEG: %(reference)s",
        locale=locale,
        reference=case["reference"],
    )
    body = recipient_gettext(
        "Guten Tag\n\n"
        "Wir haben Ihre Meldung zum Thema «%(topic)s» erhalten.\n\n"
        "Fallnummer: %(reference)s\n\n"
        "Nächster Schritt: %(next_step)s\n\n"
        "Sie können direkt auf diese E-Mail antworten. Ihre Antwort kommt "
        "zum gleichen Fall.\n\n"
        "Wie wir Ihre Angaben bearbeiten und wie lange wir sie aufbewahren: "
        "%(privacy_url)s\n\n"
        "OpenLEG",
        locale=locale,
        topic=recipient_gettext(topic.title, locale=locale),
        reference=case["reference"],
        next_step=recipient_gettext(topic.next_step, locale=locale),
        privacy_url=privacy_url,
    )
    return subject, body


def confirmation_idempotency_key(case):
    """One provider key per case, so a retried confirmation is never doubled."""
    return f"contact-case-{case['reference']}-confirmation"


def send_confirmation(case):
    """Send the confirmation that starts the case thread; record the outcome.

    Returns True when sent, False when the attempt failed and None when
    nothing was attempted: the topic sends no confirmation, or another
    attempt holds the case's confirmation claim.
    """
    if not topic_mail(case["topic"]).confirmation:
        return None
    if not contact_case.claim_confirmation(case["id"]):
        return None
    sender = agentmail_sender.current()
    if sender is None:
        contact_case.record_confirmation_failed(case["id"], "not_configured")
        return False
    subject, body = confirmation_message(case)
    with RecipientMailAttempt() as attempt:
        if not attempt.reserve(case["submitter_email"]):
            error = "recipient_limit" if attempt.capped else "limit_unavailable"
            contact_case.record_confirmation_failed(case["id"], error)
            return False
        try:
            sent = attempt.send(
                sender.send,
                to=case["submitter_email"],
                subject=subject,
                text=body,
                idempotency_key=confirmation_idempotency_key(case),
            )
        except agentmail_sender.AgentMailSendError as error:
            logger.warning("Contact case confirmation failed: %s", error)
            contact_case.record_confirmation_failed(case["id"], "send_failed")
            return False
    contact_case.record_confirmation_sent(
        case["id"], thread_id=sent.thread_id, message_id=sent.message_id
    )
    return True


def _reply_hash(*parts):
    return hashlib.sha256("\0".join(parts).encode()).hexdigest()


def reply_idempotency_key(case, message_id, text):
    """One provider key per reply text to one message of the case.

    A retry after the reply went out but was not logged reuses the key, so
    the provider returns the first reply instead of sending it again. A
    different text, or an answer to a newer message, gets its own key.
    """
    digest = _reply_hash(message_id, case["submitter_email"], text)
    return f"contact-case-{case['reference']}-reply-{digest}"


def _reply_text(text):
    return str(text or "").replace("\r\n", "\n").strip()


def _send_reply(case, text, answering):
    """Send ``text`` in the case thread and log it; False without a thread.

    ``answering`` is the newest message log id the admin saw; inbound mail
    logged after it stays unanswered. Sending the same text again resumes
    the last attempt: until it is logged, the retry answers the same message
    under the same provider key; once logged, a retry with nothing newer to
    answer sends nothing. Either way the submitter gets the reply once.
    """
    sender = agentmail_sender.current()
    target = contact_case.reply_target(case["id"], answering)
    if sender is None or target is None:
        return False
    body_hash = _reply_hash(case["submitter_email"], text)
    attempt = contact_case.begin_reply(case["id"], body_hash, *target)
    if attempt["logged_id"] is not None:
        return True
    sent = sender.reply(
        message_id=attempt["message_id"],
        to=case["submitter_email"],
        text=text,
        idempotency_key=reply_idempotency_key(case, attempt["message_id"], text),
    )
    return contact_case.record_reply(
        case["id"],
        sender=TEAM_SENDER,
        body=text,
        provider_message_id=sent.message_id,
        answered_through=attempt["answered_through"],
        attempt_id=attempt["id"],
    )


# --- Admin operations ------------------------------------------------------------

REPLY = "reply"
CLOSE = "close"
RESEND_CONFIRMATION = "resend_confirmation"
# A reply is logged whole, so it may be as long as a message log entry.
REPLY_MAX_CHARS = contact_case.MESSAGE_MAX_CHARS
# What each case status allows. Another admin or inbound mail may change the
# status after the case was loaded: closing is decided again under the case
# lock, and a reply sent while the case closed is logged and leaves it closed.
_STATUS_OPERATIONS = {
    "open": frozenset({REPLY, CLOSE, RESEND_CONFIRMATION}),
    "answered": frozenset({REPLY, CLOSE, RESEND_CONFIRMATION}),
    "closed": frozenset({RESEND_CONFIRMATION}),
}
# Operations that send mail to the submitter.
_MAIL_OPERATIONS = frozenset({REPLY, RESEND_CONFIRMATION})


def _mail_operations(mail):
    """The mail operations a topic's ``Mail`` declaration allows."""
    allowed = set()
    if mail.replies:
        allowed.add(REPLY)
    if mail.confirmation:
        allowed.add(RESEND_CONFIRMATION)
    return allowed


class Outcome(enum.Enum):
    """What an admin operation on a case did, or why it did nothing."""

    DONE = "done"
    # Nothing left to do: already closed, confirmation sent or being sent.
    UNCHANGED = "unchanged"
    # The case's topic takes no mail of this kind.
    NO_MAIL = "no_mail"
    NO_SUBMITTER = "no_submitter"
    CASE_CLOSED = "case_closed"
    REPLY_TEXT_INVALID = "reply_text_invalid"
    UNFILLED_PLACEHOLDER = "unfilled_placeholder"
    NO_THREAD = "no_thread"
    NEWER_INBOUND = "newer_inbound"
    SEND_FAILED = "send_failed"


@dataclass(frozen=True)
class Result:
    outcome: Outcome
    # The reply text as the module read it, to give back as the draft.
    text: str = ""
    placeholder: str | None = None


def allowed_operations(case):
    """The admin operations the case allows in its current state."""
    allowed = set(_STATUS_OPERATIONS[case["status"]])
    allowed -= _MAIL_OPERATIONS - _mail_operations(topic_mail(case["topic"]))
    if not case["submitter_email"]:
        allowed -= _MAIL_OPERATIONS
    if case["confirmation_state"] == "sent":
        allowed.discard(RESEND_CONFIRMATION)
    return frozenset(allowed)


def reply_refusal(case):
    """Why the case takes no reply now, or None when it does."""
    if REPLY not in _STATUS_OPERATIONS[case["status"]]:
        return Outcome.CASE_CLOSED
    if not topic_mail(case["topic"]).replies:
        return Outcome.NO_MAIL
    if not case["submitter_email"]:
        return Outcome.NO_SUBMITTER
    return None


def reply(case, text, *, last_seen=None):
    """Send a team reply in the case thread and log it as outbound.

    ``last_seen`` is the newest message log id the admin's page showed; a
    reply answers up to it. Without it the reply answers everything logged,
    the same rule ``close`` applies.
    """
    text = _reply_text(text)
    # A topic without replies refuses every reply, open or closed.
    if not topic_mail(case["topic"]).replies:
        return Result(Outcome.NO_MAIL, text)
    refusal = reply_refusal(case)
    if refusal is Outcome.NO_SUBMITTER:
        return Result(refusal, text)
    if not text or len(text) > REPLY_MAX_CHARS:
        return Result(Outcome.REPLY_TEXT_INVALID, text)
    placeholder = unfilled_placeholder(case, text)
    if placeholder:
        return Result(Outcome.UNFILLED_PLACEHOLDER, text, placeholder)
    if refusal is not None:
        return Result(refusal, text)
    try:
        sent = _send_reply(case, text, last_seen)
    except agentmail_sender.AgentMailSendError:
        return Result(Outcome.SEND_FAILED, text)
    return Result(Outcome.DONE if sent else Outcome.NO_THREAD, text)


def close(case, *, last_seen=None):
    """Close the case unless inbound mail arrived after ``last_seen``.

    Without ``last_seen`` closing covers everything logged, the same rule
    ``reply`` applies.
    """
    # The store decides under the case lock: inbound mail may have reopened
    # a case this snapshot still shows as closed.
    try:
        closed = contact_case.close_case(case["id"], seen_through=last_seen)
    except contact_case.NewerInboundMessage:
        return Result(Outcome.NEWER_INBOUND)
    return Result(Outcome.DONE if closed else Outcome.UNCHANGED)


def resend_confirmation(case):
    """Send a confirmation that failed or was never sent."""
    if not topic_mail(case["topic"]).confirmation:
        return Result(Outcome.NO_MAIL)
    if not case["submitter_email"]:
        return Result(Outcome.NO_SUBMITTER)
    if RESEND_CONFIRMATION not in allowed_operations(case):
        return Result(Outcome.UNCHANGED)
    sent = send_confirmation(case)
    if sent is None:
        return Result(Outcome.UNCHANGED)
    return Result(Outcome.DONE if sent else Outcome.SEND_FAILED)


# --- Inbound mail --------------------------------------------------------------


# Stored in place of a body that could not be loaded; the case is flagged.
BODY_UNAVAILABLE = (
    "[Der Nachrichtentext fehlt. AgentMail hat ihn wegen seiner Grösse nicht "
    "mitgeliefert, und er konnte nicht geladen werden. Lesen Sie die "
    "Nachricht im AgentMail-Postfach.]"
)


def _fetched_body(message_id):
    """Load a body the webhook left out; None when it cannot be loaded."""
    sender = agentmail_sender.current()
    if sender is None or not isinstance(message_id, str) or not message_id:
        return None
    try:
        message = sender.get_message(message_id)
    except agentmail_sender.AgentMailSendError as error:
        logger.warning("Could not load a contact case message body: %s", error)
        return None
    return agentmail_event.body_text(message)


def thread_inbound(event, body_text):
    """Append a verified inbound email to its case. False when no case matches.

    Threading works without outbound sending, so a reply to an existing case
    reopens it even while new cases and team replies are switched off. A
    ``body_text`` of None means the provider left the body out; it is loaded
    through the AgentMail client, or a placeholder is stored and the case is
    flagged for an admin.
    """
    attention = None
    if body_text is None:
        if contact_case.case_id_for_thread(event.get("thread_id")) is None:
            return False
        body_text = _fetched_body(event.get("message_id"))
        if body_text is None:
            body_text, attention = BODY_UNAVAILABLE, contact_case.BODY_UNAVAILABLE
    case_id = contact_case.append_inbound(
        event.get("thread_id"),
        sender=event.get("from_email") or "",
        body=body_text,
        provider_message_id=event.get("message_id"),
        received_at=event.get("received_at"),
        attention=attention,
    )
    return case_id is not None
