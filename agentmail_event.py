# SPDX-License-Identifier: AGPL-3.0-or-later
"""Canonical AgentMail webhook event (issue #489).

One interface owns the provider payload variants behind the verified
``/api/internal/agentmail`` webhook: field precedence between the message
object and the event envelope, recipient normalization, the bounded safe
preview, and the caps. The verified route persists exactly this event
shape, so stored field names stay stable no matter which variant the
provider sends. Malformed values degrade to safe defaults instead of
raising.

``build_thread_event`` adds ``body_text``, the reply text capped at
``BODY_MAX_CHARS``, for threading onto a contact case. It is None when the
provider left the body out: AgentMail omits inline bodies above 64 KiB, and
the message then has to be fetched. The ops snapshot never stores it; it
keeps only the short preview.
"""

from html.parser import HTMLParser

MAX_RECIPIENTS = 5
PREVIEW_MAX_CHARS = 280
BODY_MAX_CHARS = 10_000
# Bound the HTML parsed for one body; the text is capped far below this.
HTML_MAX_CHARS = 1_000_000
BODY_FIELDS = ("extracted_text", "text", "extracted_html", "html")
_BLOCK_TAGS = frozenset(
    {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "blockquote"}
)
_HIDDEN_TAGS = frozenset({"script", "style", "head", "title"})


def _mapping(value):
    """Return value when it is a dict, else an empty one."""
    return value if isinstance(value, dict) else {}


def _identity(value):
    """Normalize one email identity given as dict, string, or list."""
    if isinstance(value, list):
        value = value[0] if value else ""
    if isinstance(value, dict):
        return {"email": value.get("email", ""), "name": value.get("name", "")}
    if isinstance(value, str):
        return {"email": value, "name": ""}
    return {"email": "", "name": ""}


def _recipients(value):
    """Normalize the recipient list, capped at MAX_RECIPIENTS entries."""
    if not value:
        return []
    if isinstance(value, (dict, str)):
        value = [value]
    if not isinstance(value, list):
        return []
    return [
        _identity(recipient)
        for recipient in value[:MAX_RECIPIENTS]
        if isinstance(recipient, (dict, str))
    ]


def _preview(message, data):
    """First truthy preview variant, coerced and capped at PREVIEW_MAX_CHARS."""
    preview = (
        message.get("text_preview")
        or message.get("extracted_text")
        or message.get("snippet")
        or message.get("text")
        or data.get("text_preview")
        or ""
    )
    return str(preview)[:PREVIEW_MAX_CHARS]


def build_event(data):
    """Build the canonical AgentMail event from a raw webhook payload.

    Message-level fields win over event-level fallbacks. Returns one dict
    with the stable stored field names, safe for any payload shape.
    """
    if not isinstance(data, dict):
        data = {}
    message = _mapping(data.get("message"))
    headers = _mapping(message.get("headers"))
    sender = _identity(message.get("from") or message.get("from_") or {})
    return {
        "event_type": (
            data.get("event_type") or data.get("type") or data.get("event") or "unknown"
        ),
        "event_id": data.get("event_id"),
        "inbox_id": message.get("inbox_id"),
        "message_id": (
            message.get("message_id") or message.get("id") or data.get("message_id")
        ),
        "thread_id": message.get("thread_id") or data.get("thread_id"),
        "from_email": sender.get("email") or headers.get("from") or "",
        "from_name": sender.get("name") or "",
        "to": _recipients(message.get("to")),
        "subject": message.get("subject") or headers.get("subject") or "",
        "received_at": (
            message.get("received_at")
            or message.get("timestamp")
            or data.get("received_at")
            or data.get("timestamp")
        ),
        "text_preview": _preview(message, data),
    }


class _TextParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self._hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag in _HIDDEN_TAGS:
            self._hidden += 1
        elif tag in _BLOCK_TAGS:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in _HIDDEN_TAGS:
            self._hidden = max(0, self._hidden - 1)
        elif tag in _BLOCK_TAGS:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self._hidden:
            self.parts.append(data)


def html_to_text(html):
    """Readable plain text from an HTML body: no tags, scripts or styles."""
    parser = _TextParser()
    parser.feed(str(html)[:HTML_MAX_CHARS])
    parser.close()
    lines = (" ".join(line.split()) for line in "".join(parser.parts).splitlines())
    return "\n".join(line for line in lines if line)


def body_text(message):
    """The new reply text from a message object, capped; None when omitted.

    Plain text wins over HTML, and extracted text (without the quoted
    history) wins over the full body. HTML that yields no visible text, for
    example because the cap cut it inside a large inline image, also counts
    as omitted.
    """
    message = _mapping(message)
    if not any(isinstance(message.get(name), str) for name in BODY_FIELDS):
        return None
    text = message.get("extracted_text") or message.get("text")
    if not text:
        html = message.get("extracted_html") or message.get("html")
        text = html_to_text(html) if html else ""
        if html and not text:
            return None
    return str(text)[:BODY_MAX_CHARS]


def build_thread_event(data):
    """The canonical event plus the capped body text for case threading."""
    message = _mapping(data.get("message")) if isinstance(data, dict) else {}
    return {**build_event(data), "body_text": body_text(message)}


def snapshot_payload(event):
    """The stored ops-snapshot shape: the canonical event without the body."""
    return {key: value for key, value in event.items() if key != "body_text"}
