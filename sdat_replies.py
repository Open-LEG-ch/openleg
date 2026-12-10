# SPDX-License-Identifier: AGPL-3.0-or-later
"""SDAT protocol replies for received deliveries (VSE SDAT-CH Annex 1).

Where OpenLEG is the SDAT receiver of an exchange, it owes the sender:

- a 313 Model Error Report for a structural error in a message whose header
  can be interpreted (Annex 1 section 2.3),
- a 312 Acknowledgement of Acceptance for a structurally accepted message when
  the sender asked for one,
- nothing for an accepted message without such a request.

No schema validation runs yet, so a 313 is recorded only for the structural
failures the E66 parser itself reports. Detecting a 312 request is deferred
to the renderer follow-up, so current imports never record a 312.

A delivery whose envelope or header cannot be interpreted goes to the separate
syntax-error process: the sender is told by e-mail or phone, so the ledger
records it for manual handling and sends nothing.

A reply is due one working day after receipt: at the same local time on the
next working day at OpenLEG's seat. A delivery received on a weekend or
holiday is due at the end of the next working day. Weekends and the
configured holidays do not count as working days.

This module decides, records and sends. The reply XML comes from a renderer
seam. Until a renderer validated against the SDAT-CH schemas is configured,
replies stay pending and show up as overdue, so nothing is sent unchecked.

Logs and stored rows hold header identifiers only, never meter data.
"""

from __future__ import annotations

import contextlib
import ftplib
import hashlib
import io
import logging
import os
import xml.etree.ElementTree as ET
import zlib
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from defusedxml.common import DefusedXmlException
from defusedxml.ElementTree import iterparse as _safe_iterparse

logger = logging.getLogger(__name__)

MODEL_ERROR = "313"
ACCEPTANCE = "312"
SYNTAX_ERROR = "syntax_error"
KINDS = (MODEL_ERROR, ACCEPTANCE, SYNTAX_ERROR)

PENDING = "pending"
# The reply's final file may exist on the server; whether it does decides
# between sent and manual reconciliation, never a second upload.
PUBLISHING = "publishing"
SENT = "sent"
FAILED = "failed"
MANUAL = "manual"
STATES = (PENDING, PUBLISHING, SENT, FAILED, MANUAL)

# last_error of a reply moved to manual because its publish is unconfirmed.
PUBLISH_UNCONFIRMED = "publish_unconfirmed"

# A pass that marks a reply publishing owns its rename until the recorded
# deadline, PUBLISH_WINDOW later. It starts the rename only within
# RENAME_START_LIMIT, which leaves the rest of the window for the rename
# round trip (each FTP command times out after a minute). Another pass
# reconciles the reply only once the deadline has passed, so a pass whose
# lock session died cannot rename a reply that was already handed over.
PUBLISH_WINDOW = timedelta(minutes=15)
RENAME_START_LIMIT = timedelta(minutes=5)

# Annex 1, Abbildung 2: E14 "Other reason". A finer reason needs the
# validation result that a schema-backed renderer will provide.
DEFAULT_REASON = "E14"

DEFAULT_REPLY_DIR = "/out"
SEAT_TIMEZONE = ZoneInfo("Europe/Zurich")
HEADER_SCAN_BYTES = 1024 * 1024
_MAX_DEPTH = 64


class ReplyRenderingUnavailable(RuntimeError):
    """No renderer validated against the SDAT-CH reply schemas is configured."""


class ListingUnclear(RuntimeError):
    """The listing names the reply but does not show it as a regular file."""


@dataclass(frozen=True)
class Exchange:
    """One receiver EIC and document type for which OpenLEG must reply."""

    receiver_eic: str
    document_type: str


@dataclass(frozen=True)
class ReplyConfig:
    exchanges: frozenset[Exchange]
    reply_dir: str = DEFAULT_REPLY_DIR
    holidays: frozenset[date] = frozenset()

    def responsible_for(self, header: ReceivedHeader) -> bool:
        return Exchange(header.receiver_eic, header.document_type) in self.exchanges


def load_config(env: dict[str, str] | None = None) -> ReplyConfig:
    """Read the reply settings.

    ``OPENLEG_SDAT_REPLY_EXCHANGES`` lists ``RECEIVER_EIC:DOCUMENT_TYPE`` pairs,
    comma separated. Empty means OpenLEG is not the receiver of any exchange.
    ``OPENLEG_SDAT_REPLY_DIR`` overrides the default ``/out`` directory, for a
    bilateral agreement. ``OPENLEG_SDAT_REPLY_HOLIDAYS`` lists ISO dates that
    do not count as working days at OpenLEG's seat.
    """
    env = dict(os.environ if env is None else env)
    exchanges = set()
    for item in (env.get("OPENLEG_SDAT_REPLY_EXCHANGES") or "").split(","):
        item = item.strip()
        if not item:
            continue
        receiver, separator, document_type = item.rpartition(":")
        if not separator or not receiver.strip() or not document_type.strip():
            raise ValueError("OPENLEG_SDAT_REPLY_EXCHANGES needs RECEIVER_EIC:TYPE")
        exchanges.add(Exchange(receiver.strip(), document_type.strip().upper()))
    holidays = {
        date.fromisoformat(value.strip())
        for value in (env.get("OPENLEG_SDAT_REPLY_HOLIDAYS") or "").split(",")
        if value.strip()
    }
    reply_dir = (env.get("OPENLEG_SDAT_REPLY_DIR") or "").strip() or DEFAULT_REPLY_DIR
    return ReplyConfig(frozenset(exchanges), reply_dir, frozenset(holidays))


@dataclass(frozen=True)
class ReceivedHeader:
    """The header attributes Annex 1 section 2.3 requires for a reply."""

    sender_eic: str
    sender_role: str
    receiver_eic: str
    receiver_role: str
    document_id: str
    document_type: str
    created_at: datetime
    business_domain: str | None = None
    # How a sender asks for a 312 is defined by the message schema, which the
    # renderer follow-up will read. Until then no request is recognised, so
    # no 312 is ever recorded.
    acceptance_requested: bool = False


def _local(tag) -> str:
    return str(tag).rsplit("}", 1)[-1]


def _find(element, *names):
    for name in names:
        if element is None:
            return None
        element = next((c for c in element if _local(c.tag) == name), None)
    return element


def _code(element, *names) -> str | None:
    found = _find(element, *names)
    if found is None:
        return None
    coded = _find(found, "ebIXCode")
    text = (coded if coded is not None else found).text
    return text.strip() if text and text.strip() else None


def _header_from(header) -> ReceivedHeader | None:
    values = {
        "sender_eic": _code(header, "Sender", "ID", "EICID"),
        "sender_role": _code(header, "Sender", "Role"),
        "receiver_eic": _code(header, "Receiver", "ID", "EICID"),
        "receiver_role": _code(header, "Receiver", "Role"),
        "document_id": _code(header, "InstanceDocument", "DocumentID"),
        "document_type": _code(header, "InstanceDocument", "DocumentType"),
        "created": _code(header, "InstanceDocument", "Creation"),
    }
    if any(value is None for value in values.values()):
        return None
    try:
        # Python 3.11 needs the explicit offset for a trailing Z.
        created = datetime.fromisoformat(
            values.pop("created").replace("Z", "+00:00")  # noqa: FURB162
        )
    except ValueError:
        return None
    if created.tzinfo is None:
        created = created.replace(tzinfo=UTC)
    try:
        created = created.astimezone(UTC)
    except (OverflowError, ValueError, OSError):
        return None
    return ReceivedHeader(
        **values,
        created_at=created,
        business_domain=_code(header, "BusinessScopeProcess", "BusinessDomainType"),
    )


def read_header(content: bytes | str) -> ReceivedHeader | None:
    """Return the interpretable header of a delivery, or ``None``.

    Parsing stops at the end of the first ``*HeaderInformation`` child of the
    root and never reads more than ``HEADER_SCAN_BYTES``. Earlier siblings are
    cleared as they end, so the body is never held in memory.
    """
    if isinstance(content, str):
        content = content.encode("utf-8")
    source = io.BytesIO(content[:HEADER_SCAN_BYTES])
    depth = 0
    try:
        for event, element in _safe_iterparse(source, events=("start", "end")):
            if event == "start":
                depth += 1
                if depth > _MAX_DEPTH:
                    return None
                continue
            depth -= 1
            if depth == 1:
                if _local(element.tag).endswith("HeaderInformation"):
                    return _header_from(element)
                element.clear()
    except (
        ET.ParseError,
        DefusedXmlException,
        LookupError,
        ValueError,
        OverflowError,
    ):
        return None
    return None


@dataclass(frozen=True)
class Decision:
    kind: str | None
    reason: str | None = None


def decide(header: ReceivedHeader | None, *, structurally_valid: bool) -> Decision:
    """Choose the reply Annex 1 requires for one received message.

    ``structurally_valid`` is False when the message failed structural
    checks; today that means the E66 parser rejected it, since no schema
    validation runs yet. Errors on OpenLEG's side, such as unavailable storage, are not
    the sender's and must not be reported as a model error; callers decide
    again once the message has been read.
    """
    if header is None:
        return Decision(SYNTAX_ERROR)
    if not structurally_valid:
        return Decision(MODEL_ERROR, DEFAULT_REASON)
    if header.acceptance_requested:
        return Decision(ACCEPTANCE)
    return Decision(None)


def is_working_day(day: date, holidays: Iterable[date] = ()) -> bool:
    return day.weekday() < 5 and day not in set(holidays)


def due_at(received_at: datetime, holidays: Iterable[date] = ()) -> datetime:
    """Deadline one working day after receipt at OpenLEG's seat.

    A message received on a working day is due at the same local time on the
    next working day, not at the end of that day. One received on a weekend
    or holiday is due at the end of the next working day.
    """
    holidays = frozenset(holidays)
    local = received_at.astimezone(SEAT_TIMEZONE)
    day = local.date() + timedelta(days=1)
    while not is_working_day(day, holidays):
        day += timedelta(days=1)
    if is_working_day(local.date(), holidays):
        deadline = datetime.combine(day, local.timetz().replace(tzinfo=None))
    else:
        deadline = datetime.combine(day, time(23, 59, 59))
    return deadline.replace(tzinfo=SEAT_TIMEZONE).astimezone(UTC)


@dataclass(frozen=True)
class Reply:
    """One owed reply as recorded in the ledger."""

    id: int
    territory: str
    kind: str
    reason: str | None
    original: ReceivedHeader
    received_at: datetime
    due_at: datetime
    state: str = PENDING
    attempts: int = 0
    publish_deadline: datetime | None = None


def file_name(reply: Reply) -> str:
    """SDAT file name (Grundlagen 4.11): time, sender, type, receiver, free text.

    The reply's sender is the original receiver. The free text is a hash of
    the ledger identity, so every retry writes the same name and a finished
    upload is recognised instead of repeated.
    """
    original = reply.original
    stamp = reply.received_at.astimezone(UTC).strftime("%Y%m%d_%H%M%S")
    digest = hashlib.sha256(
        f"{reply.territory}|{original.sender_eic}|{original.document_id}|"
        f"{reply.kind}".encode()
    ).hexdigest()[:20]
    parts = (stamp, original.receiver_eic, reply.kind, original.sender_eic, digest)
    return "_".join(parts).upper() + ".xml"


def unavailable_renderer(_reply: Reply) -> bytes:
    raise ReplyRenderingUnavailable


Renderer = Callable[[Reply], bytes]
Clock = Callable[[], datetime]


def _now() -> datetime:
    return datetime.now(UTC)


def send_due(
    store,
    transport,
    *,
    renderer: Renderer = unavailable_renderer,
    clock: Clock = _now,
) -> dict:
    """Send every pending or failed reply once; return per-state counts.

    Uploads go to a ``.part`` name first and are renamed, so an interrupted
    send never leaves a partial reply under the final name. The reply is
    marked publishing, with a publish deadline, before the rename. From then
    on it is never uploaded again: a retry marks it sent when its final file
    is present, and moves it to manual only when the deadline has passed and
    a directory listing shows it absent, because the receiver may already
    have taken it. A pass renames only early in its own window.

    Callers serialize passes (``send_configured`` holds the store's send
    lock). Every state change is still compare-and-set: when the row has
    moved on since it was read, nothing is renamed and it counts as skipped.
    """
    counts = {"sent": 0, "failed": 0, "waiting": 0, "manual": 0, "skipped": 0}
    for reply in store.unsent_replies():
        counts[_send_one(store, transport, reply, renderer, clock)] += 1
    return counts


def _skipped(reply: Reply) -> str:
    logger.warning("[SDAT] Reply %s changed state elsewhere; skipped", reply.id)
    return "skipped"


def _send_one(store, transport, reply: Reply, renderer: Renderer, clock: Clock) -> str:
    name = file_name(reply)
    if reply.state == PUBLISHING:
        return _reconcile(store, transport, reply, name, clock)
    try:
        content = renderer(reply)
    except ReplyRenderingUnavailable:
        return "waiting"
    try:
        present = transport.exists(name)
        if not present:
            transport.upload(name + ".part", content)
    except Exception as exc:
        logger.warning("[SDAT] Reply %s not sent: %s", reply.id, type(exc).__name__)
        if not store.mark_failed(reply.id, type(exc).__name__, reply.state):
            return _skipped(reply)
        return "failed"
    expected = reply.state
    if not present:
        started = clock()
        if not store.mark_publishing(reply.id, reply.state, started + PUBLISH_WINDOW):
            return _skipped(reply)
        expected = PUBLISHING
        if clock() >= started + RENAME_START_LIMIT:
            # Too late to rename safely: another pass may reconcile it soon.
            logger.warning("[SDAT] Reply %s publish window passed", reply.id)
            return "failed"
        try:
            transport.rename(name + ".part", name)
        except Exception as exc:
            logger.warning(
                "[SDAT] Reply %s publish unconfirmed: %s",
                reply.id,
                type(exc).__name__,
            )
            return "failed"
    if not store.mark_sent(reply.id, name, expected):
        return _skipped(reply)
    logger.info("[SDAT] Reply %s sent as %s", reply.id, reply.kind)
    return "sent"


def _reconcile(store, transport, reply: Reply, name: str, clock: Clock) -> str:
    """Settle a reply whose final rename may or may not have happened.

    A present file marks it sent at once. Only a listing that omits the name
    after the publish deadline moves it to manual: before that, the pass that
    marked it may still rename. An unreadable listing leaves it publishing
    for the next pass.
    """
    try:
        present = transport.exists(name)
    except Exception as exc:
        logger.warning(
            "[SDAT] Reply %s still unconfirmed: %s", reply.id, type(exc).__name__
        )
        return "failed"
    if present:
        if not store.mark_sent(reply.id, name, PUBLISHING):
            return _skipped(reply)
        logger.info("[SDAT] Reply %s confirmed sent", reply.id)
        return "sent"
    now = clock()
    if reply.publish_deadline is None or now < reply.publish_deadline:
        return "waiting"
    if not store.mark_manual(reply.id, PUBLISH_UNCONFIRMED, now):
        return _skipped(reply)
    logger.warning("[SDAT] Reply %s needs manual reconciliation", reply.id)
    return "manual"


class DatahubTransport:
    """Write replies to the configured FTPES acknowledgement directory."""

    def __init__(self, client, reply_dir: str = DEFAULT_REPLY_DIR):
        self._client = client
        self._dir = reply_dir.rstrip("/") or "/"

    def _path(self, name: str) -> str:
        return f"{self._dir}/{name}" if self._dir != "/" else f"/{name}"

    def exists(self, name: str) -> bool:
        """True or False only from a successful listing of the reply directory.

        A failed command says nothing about the file: 550 also means
        permission denied, so every error is raised as unknown. MLSD is used
        where the server has it; NLST only when MLSD is not implemented.
        An MLSD entry with the name that is not typed as a regular file is
        unknown too. NLST gives no types, so there a matching name counts as
        present.
        """
        try:
            entries = list(self._client.mlsd(self._dir, facts=["type"]))
        except ftplib.error_perm as exc:
            if not str(exc).startswith(("500", "502")):
                raise
            names = self._client.nlst(self._dir)
            return any(entry.rsplit("/", 1)[-1] == name for entry in names)
        for entry, facts in entries:
            if entry.rsplit("/", 1)[-1] != name:
                continue
            if str(facts.get("type", "")).lower() != "file":
                raise ListingUnclear
            return True
        return False

    def upload(self, name: str, content: bytes) -> None:
        self._client.storbinary(f"STOR {self._path(name)}", io.BytesIO(content))

    def rename(self, source: str, target: str) -> None:
        self._client.rename(self._path(source), self._path(target))


def record_for_file(
    store,
    config: ReplyConfig,
    *,
    territory: str,
    content: bytes | str | None,
    structurally_valid: bool,
    received_at: datetime,
    fingerprint: str | None = None,
) -> str | None:
    """Record the reply one received file requires; return its kind or None.

    Files for exchanges OpenLEG does not answer record nothing. Unreadable
    envelopes record a manual syntax-error case only when OpenLEG answers
    some exchange, because the sender cannot be read from them. Such a case
    is keyed by ``fingerprint``, the SHA-256 of the delivered bytes, which
    defaults to the hash of ``content``.
    """
    if not config.exchanges:
        return None
    header = read_header(content) if content is not None else None
    if header is None and fingerprint is None:
        raw = content.encode("utf-8") if isinstance(content, str) else content
        fingerprint = hashlib.sha256(raw or b"").hexdigest()
    kind, _new = _record_header(
        store,
        config,
        header,
        territory=territory,
        structurally_valid=structurally_valid,
        received_at=received_at,
        fingerprint=fingerprint,
    )
    return kind


def _record_header(
    store,
    config: ReplyConfig,
    header: ReceivedHeader | None,
    *,
    territory: str,
    structurally_valid: bool,
    received_at: datetime,
    fingerprint: str | None,
) -> tuple[str | None, bool]:
    """Record the decided reply; return its kind and whether the row is new."""
    if header is not None and not config.responsible_for(header):
        return None, False
    decision = decide(header, structurally_valid=structurally_valid)
    if decision.kind is None:
        return None, False
    new = store.record_reply(
        territory=territory,
        kind=decision.kind,
        reason=decision.reason,
        original=header,
        received_at=received_at,
        due_at=due_at(received_at, config.holidays),
        fingerprint=fingerprint if header is None else None,
    )
    return decision.kind, bool(new)


def summary(store, now: datetime | None = None) -> dict:
    """Counts per state plus overdue, for the operator view."""
    return store.reply_summary(now or datetime.now(UTC))


def configured_renderer() -> Renderer | None:
    """The validated reply renderer, or None while none is configured."""
    return None


def send_configured(store=None, *, renderer=None, connect=None, env=None) -> dict:
    """Send due replies over the Datahub FTPES channel, when configured.

    Nothing connects while no exchange is configured or no renderer exists.
    Failures are reported by type name only, because connector errors can
    carry credentials.
    """
    config = load_config(env)
    if not config.exchanges:
        return {"status": "not_configured"}
    renderer = renderer or configured_renderer()
    if renderer is None:
        return {"status": "renderer_unavailable"}
    if store is None:
        from store.sdat_replies import DatabaseReplyStore

        store = DatabaseReplyStore()
    # The pass store does every ledger change of the pass on the connection
    # that holds the send lock.
    with store.exclusive_pass() as pass_store:
        if pass_store is None:
            logger.info("[SDAT] Another reply pass is running; skipped")
            return {"status": "busy"}
        return _send_with_channel(pass_store, config, renderer, connect, env)


def _send_with_channel(store, config: ReplyConfig, renderer, connect, env) -> dict:
    if connect is None:
        import sdat_datahub

        def connect():
            return sdat_datahub.connect(sdat_datahub.load_config(env))

    try:
        client = connect()
    except Exception as exc:
        logger.warning("[SDAT] Reply channel unavailable: %s", type(exc).__name__)
        return {"status": "channel_unavailable"}
    try:
        counts = send_due(
            store, DatahubTransport(client, config.reply_dir), renderer=renderer
        )
    finally:
        with contextlib.suppress(Exception):
            client.quit()
    return {"status": "ran", **counts}


_STRUCTURAL_FAILURES = frozenset({"invalid_document", "unreadable"})
_DELIVERY_SUFFIXES = (".xml", ".xml.gz")
_BOM_AND_SPACE = b"\xef\xbb\xbf \t\r\n"


def _stored(path: str):
    """The file as stored: the path itself, or its packed ``.gz`` sibling."""
    from pathlib import Path

    for candidate in (Path(path), Path(path + ".gz")):
        if candidate.is_file():
            return candidate
    return None


def _read_received(path: str) -> bytes | None:
    import gzip

    stored = _stored(path)
    if stored is None:
        return None
    try:
        # Same check as the importer's: the packed suffix in any case.
        if stored.name.lower().endswith(".gz"):
            with gzip.open(stored, "rb") as handle:
                return handle.read(HEADER_SCAN_BYTES)
        with stored.open("rb") as handle:
            return handle.read(HEADER_SCAN_BYTES)
    except (OSError, EOFError, zlib.error):
        return None


def _fingerprint(path: str) -> str | None:
    """SHA-256 of the delivered bytes as stored; nothing of them is kept."""
    stored = _stored(path)
    if stored is None:
        return None
    digest = hashlib.sha256()
    try:
        with stored.open("rb") as handle:
            while chunk := handle.read(1024 * 1024):
                digest.update(chunk)
    except OSError:
        return None
    return digest.hexdigest()


def _received_at(path: str) -> datetime:
    stored = _stored(path)
    if stored is not None:
        with contextlib.suppress(OSError):
            return datetime.fromtimestamp(stored.stat().st_mtime, UTC)
    return datetime.now(UTC)


def _record_outcome(store, config: ReplyConfig, outcome, *, territory: str) -> bool:
    import sdat_import

    codes = {diagnostic.code for diagnostic in outcome.diagnostics}
    if outcome.status in (sdat_import.IMPORTED, sdat_import.ALREADY):
        valid = True
    elif outcome.status == sdat_import.FAILED and codes & _STRUCTURAL_FAILURES:
        valid = False
    elif outcome.status == sdat_import.SKIPPED:
        # The importer skips XML it cannot recognise as E66, including an
        # envelope cut off before its type. Only an unreadable header counts.
        valid = None
    else:
        return False
    content = _read_received(outcome.path)
    if content is None:
        # A packed delivery that cannot be unpacked is still a delivery.
        unreadable = sdat_import.UNREADABLE in codes and outcome.status == (
            sdat_import.FAILED
        )
        if not (unreadable and outcome.path.lower().endswith(_DELIVERY_SUFFIXES)):
            return False
        header = None
    elif content.lstrip(_BOM_AND_SPACE).startswith(b"<"):
        header = read_header(content)
    else:
        # Non-XML files get no reply (Annex 1, section 2.2 (4)).
        return False
    if valid is None and header is not None:
        return False
    fingerprint = None
    if header is None:
        fingerprint = _fingerprint(outcome.path)
        if fingerprint is None:
            return False
    _kind, new = _record_header(
        store,
        config,
        header,
        territory=territory,
        structurally_valid=bool(valid),
        received_at=_received_at(outcome.path),
        fingerprint=fingerprint,
    )
    return new


def record_for_report(store, config: ReplyConfig, report, *, territory: str) -> int:
    """Record the replies an import report requires; return how many were new.

    Imported files are structurally accepted. Files the E66 parser rejected,
    or could not read, are structural failures. A skipped or unreadable SDAT
    delivery candidate (XML content, or a ``.xml``/``.xml.gz`` file that
    cannot be unpacked) whose header cannot be read becomes a manual
    syntax-error case. Non-XML files get no reply (Annex 1, section 2.2 (4)).
    Other outcomes, such as unavailable storage, are OpenLEG's problem and are
    decided again on the next run. A fault on one file is logged by type and
    the next file still gets its reply.
    """
    if not config.exchanges:
        return 0
    recorded = 0
    for outcome in report.files:
        try:
            if _record_outcome(store, config, outcome, territory=territory):
                recorded += 1
        except Exception as exc:
            logger.warning(
                "[SDAT] Reply not recorded for one file: %s", type(exc).__name__
            )
    return recorded
