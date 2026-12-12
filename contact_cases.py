# SPDX-License-Identifier: AGPL-3.0-or-later
"""Contact cases: public topic forms, confirmation mail, replies and threading.

A contact case is one submission from a public topic form plus the email
exchange that follows. Topics form a closed registry; each declares its form
fields, its German source labels and its reply templates. The case is saved
before any mail goes out, and every outbound message goes through
``agentmail_sender``. A failed confirmation is recorded on the case and can be
resent from the admin case page.

The confirmation never echoes text the submitter wrote, so a form cannot be
used to send arbitrary content to a third party.
"""

import logging
import re
import secrets
import time
from dataclasses import dataclass, field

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
_URL = re.compile(r"https?://[^\s<>\"']{1,490}", re.IGNORECASE)


@dataclass(frozen=True)
class FormField:
    name: str
    label: str
    kind: str = "text"  # text, email, url, textarea or choice
    required: bool = True
    max_length: int = 200
    choices: tuple = ()
    hint: str = ""


@dataclass(frozen=True)
class Topic:
    key: str
    slug: str
    title: str
    intro: str
    next_step: str
    fields: tuple
    reply_templates: tuple = field(default=())


# Every public topic starts with the submitter and ends with the message.
_NAME = FormField("name", gettext_noop("Ihr Name"))
_EMAIL = FormField("email", gettext_noop("Ihre E-Mail-Adresse"), kind="email")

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
                choices=(
                    ("portal", gettext_noop("Über ein Online-Portal")),
                    ("email", gettext_noop("Per E-Mail")),
                    ("pdf", gettext_noop("Mit einem unterschriebenen PDF")),
                    ("api", gettext_noop("Über eine Schnittstelle (API)")),
                    ("other", gettext_noop("Anders oder noch nicht festgelegt")),
                ),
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
    ),
}
_BY_SLUG = {topic.slug: topic for topic in TOPICS.values()}


def enabled():
    """Contact cases exist only where AgentMail sending is configured."""
    return agentmail_sender.current() is not None


def topic_for_slug(slug):
    return _BY_SLUG.get(slug)


def topic_title(key):
    topic = TOPICS.get(key)
    return topic.title if topic else key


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
        elif spec.kind == "choice" and value not in dict(spec.choices):
            errors[spec.name] = gettext_noop("Wählen Sie eine der Möglichkeiten.")
        values[spec.name] = value
    return values, errors


def open_case(topic, values, *, locale, form_nonce):
    """Save the case with the submission as its first message log entry.

    Returns None when the form token's nonce already opened a case.
    """
    structured = {
        key: value
        for key, value in values.items()
        if key not in ("name", "email", "message")
    }
    return contact_case.create_case(
        topic=topic.key,
        submitter_name=values["name"],
        submitter_email=values["email"],
        locale=locale,
        fields=structured,
        message=values["message"],
        form_nonce=form_nonce,
    )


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
    another attempt holds the case's confirmation claim.
    """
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


class ReplyUnavailable(RuntimeError):
    """The case has no thread to reply in, or it is closed."""


def reply(case, text, *, answering=None):
    """Send a team reply in the case thread and log it as outbound.

    ``answering`` is the newest message log id the admin saw; inbound mail
    logged after it stays unanswered.
    """
    sender = agentmail_sender.current()
    target = contact_case.reply_target(case["id"], answering)
    if sender is None or target is None or case["status"] == "closed":
        raise ReplyUnavailable
    message_id, through = target
    sent = sender.reply(message_id=message_id, to=case["submitter_email"], text=text)
    if not contact_case.record_reply(
        case["id"],
        sender=TEAM_SENDER,
        body=text,
        provider_message_id=sent.message_id,
        answered_through=through,
    ):
        raise ReplyUnavailable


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
