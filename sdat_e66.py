# SPDX-License-Identifier: AGPL-3.0-or-later
"""Parser für Swiss ebIX E66 Messdaten (ValidatedMeteredData_16).

Ein E66 Dokument liefert pro Messpunkt, Richtung und Produktkanal eine eigene
Zeitreihe. Dieser Parser faltet die drei Produktkanäle eines Paars aus Messpunkt
und Richtung zu einer breiten Zeile zusammen:

    total_kwh      Gesamtenergie (ebIXCode 8716867000030)
    grid_kwh       Netzanteil (VSENationalCode 2404050010124)
    community_kwh  LEG-Anteil (VSENationalCode 2404050010123)

Beobachtungen tragen keinen Zeitstempel. Der Zeitstempel entsteht aus dem
Intervallbeginn des Blocks plus (Sequence - 1) mal Auflösung und bezeichnet
immer den **Beginn** des Intervalls. Alle Zeitstempel sind UTC.

Dieses Modul bleibt bewusst getrennt von `meter_data`: jenes speichert pro
Gebäude, dieses pro Messpunkt.
"""

import decimal
import logging
import re
import xml.etree.ElementTree as ET
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from io import StringIO

from defusedxml.common import DefusedXmlException
from defusedxml.ElementTree import fromstring as _safe_xml_fromstring
from defusedxml.ElementTree import iterparse as _safe_xml_iterparse

logger = logging.getLogger(__name__)

E66_PRODUCT_TOTAL = "8716867000030"
E66_PRODUCT_GRID = "2404050010124"
E66_PRODUCT_COMMUNITY = "2404050010123"

CHANNEL_BY_PRODUCT_CODE = {
    E66_PRODUCT_TOTAL: "total",
    E66_PRODUCT_GRID: "grid",
    E66_PRODUCT_COMMUNITY: "community",
}

DIRECTION_CONSUMPTION = "consumption"
DIRECTION_PRODUCTION = "production"

# Zwei unabhängig auf drei Stellen gerundete Werte weichen von der gerundeten
# Summe um bis zu 0.001 ab. 0.0015 lässt etwas Luft.
E66_BALANCE_TOLERANCE_KWH = Decimal("0.0015")

# Veracity flags (#517): heuristische, konservative Schwellen. Ein falscher
# Alarm muss billig wegzudismissen sein, ein übersehenes Muster ist
# akzeptabel. 32 identische ungleich-Null Intervalle sind acht Stunden
# konstanter Last über Tag und Nacht hinweg: für einen Haushalt unrealistisch.
E66_FLATLINE_INTERVALS = 32
# Ein Sprung ist ein Vielfaches des Medians der ungleich-Null Werte derselben
# Reihe, aber mindestens 20 kWh pro Intervall (80 kW Dauerlast): eine
# Elektroauto-Ladung allein löst keinen Flag aus.
E66_MAGNITUDE_JUMP_FACTOR = 20
E66_MAGNITUDE_JUMP_MIN_KWH = Decimal(20)

MAX_E66_BYTES = 64 * 1024 * 1024

_RESOLUTION_UNIT_MINUTES = {"MIN": 1, "HOUR": 60}

# Profil C40 (Lastgänge / Einspeisegänge an LEG-Vertreter) liefert jeden Block
# mit "Resolution = 15min": VSE SDAT-CH 2025 V2, §1.12.3, S. 53,
# https://www.strom.ch/de/media/13628/download#page=53. Eine andere Auflösung
# in einem C40 Dokument ist ein Formatfehler (#1057). Andere Profile prüft der
# Parser nicht.
_PROFILE_RESOLUTION_MINUTES = {"C40": 15}

_PARSE_ERRORS = (
    ET.ParseError,
    DefusedXmlException,
    KeyError,
    TypeError,
    ValueError,
    AttributeError,
)


def _local_name(tag) -> str:
    """Elementname ohne Namespace."""
    return str(tag).rsplit("}", 1)[-1]


def _child(element, name):
    if element is None:
        return None
    for candidate in element:
        if _local_name(candidate.tag) == name:
            return candidate
    return None


def _path(element, *names):
    current = element
    for name in names:
        current = _child(current, name)
        if current is None:
            return None
    return current


def _text(element, *names):
    found = _path(element, *names) if names else element
    if found is None or found.text is None:
        return None
    value = found.text.strip()
    return value or None


def _utc(value):
    """ISO 8601 mit Z in ein zeitzonenbewusstes UTC-datetime umwandeln."""
    if not value:
        return None
    # Preserve rejection of Z as a date/time separator, even on Python 3.11.
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))  # noqa: FURB162
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def mask_point_id(metering_point_id) -> str:
    """Messpunkt-ID auf die letzten sechs Zeichen kürzen.

    Messpunkt-IDs sind Personendaten, sobald sie mit dem Register verknüpft
    sind. Ausgaben und Logs zeigen nur das Kürzel.
    """
    if not metering_point_id:
        return ""
    point_id = str(metering_point_id)
    suffix = point_id[-6:]
    return "..." + (
        suffix if len(point_id) > 6 and suffix.isascii() and suffix.isalnum() else ""
    )


def is_e66_document(xml_content) -> bool:
    """Ohne vollständiges Parsen prüfen, ob ein E66 Dokument vorliegt."""
    if not xml_content:
        return False
    head = xml_content[:4096]
    return "ValidatedMeteredData_" in head and "E66" in head


def is_e31_document(xml_content) -> bool:
    """Ohne vollständiges Parsen prüfen, ob ein E31 Dokument vorliegt.

    Der Import überspringt E31, braucht aber den Unterschied zu einer sonst
    unbekannten Datei: "kein E66" heisst nicht "also E31".
    """
    if not xml_content:
        return False
    head = xml_content[:4096]
    return "AggregatedMeteredData_" in head and "E31" in head


def has_e31_header(prefix: str) -> bool:
    """Confirm E31 from the root and its first child in a bounded XML prefix."""
    return header_document_type(StringIO(prefix)) == "E31"


_HEADER_TYPE_PATH = ("InstanceDocument", "DocumentType", "ebIXCode")
# Open elements stay in memory until they end. A delivery nests about five
# levels deep, so a file deeper than this before its header ends is unknown.
MAX_HEADER_SCAN_DEPTH = 64


def _earlier_sibling_named(parent, element, name) -> bool:
    for sibling in parent:
        if sibling is element:
            return False
        if _local_name(sibling.tag) == name:
            return True
    return False


class _CappedReader:
    """Report end of input once more than ``limit`` UTF-8 bytes were read."""

    def __init__(self, source, limit):
        self._source = source
        self._left = limit

    def read(self, size=-1):
        if self._left < 0:
            return ""
        chunk = self._source.read(size)
        self._left -= (
            len(chunk.encode("utf-8")) if isinstance(chunk, str) else len(chunk)
        )
        return "" if self._left < 0 else chunk


def header_document_type(source) -> str | None:
    """Read "E66" or "E31" from the parsed header, or return ``None``.

    ``source`` is a text or binary file object. E66 follows ``parse_e66_xml``:
    the first direct child of the root whose name ends in "HeaderInformation"
    decides, whatever the root is called. E31 stays strict: an
    AggregatedMeteredData_ root whose first child is that header. Comments,
    CDATA and processing instructions cannot change the answer, unlike the
    substring checks above (#1092).

    Parsing stops once the header ends. Every finished element that cannot
    hold the ebIXCode is dropped as it ends, so memory stays flat however
    large the content before the header is. Open elements cannot be dropped,
    so nesting deeper than ``MAX_HEADER_SCAN_DEPTH`` returns ``None``. Text
    is buffered until its element ends, so the scan also stops at
    ``MAX_E66_BYTES``, the size ``parse_e66_xml`` refuses anyway.
    """
    try:
        stack = []
        root_name = ""
        header = None
        header_is_first_child = False
        seen_child = False
        capped = _CappedReader(source, MAX_E66_BYTES)
        for event, element in _safe_xml_iterparse(capped, events=("start", "end")):
            if event == "start":
                if len(stack) >= MAX_HEADER_SCAN_DEPTH:
                    return None
                if not stack:
                    root_name = _local_name(element.tag)
                elif len(stack) == 1:
                    if header is None and _local_name(element.tag).endswith(
                        "HeaderInformation"
                    ):
                        header = element
                        header_is_first_child = not seen_child
                    seen_child = True
                stack.append(element)
                continue
            stack.pop()
            if not stack:
                return None  # The root ended without a header.
            if element is header:
                code = _text(header, *_HEADER_TYPE_PATH)
                if code == "E66":
                    return "E66"
                if (
                    code == "E31"
                    and header_is_first_child
                    and root_name.startswith("AggregatedMeteredData_")
                ):
                    return "E31"
                return None
            parent = stack[-1]
            # Inside the header keep only the first element on the path to
            # the ebIXCode at each level, which is what _text reads.
            level = len(stack) - 2
            if (
                header is not None
                and len(stack) >= 2
                and stack[1] is header
                and level < len(_HEADER_TYPE_PATH)
                and _local_name(element.tag) == _HEADER_TYPE_PATH[level]
                and not _earlier_sibling_named(
                    parent, element, _HEADER_TYPE_PATH[level]
                )
            ):
                continue
            # Events trail the parser by a chunk, so later siblings may exist
            # already. Earlier ones were dropped, bar at most one kept path
            # element, so this element sits at the front.
            for index, child in enumerate(parent):
                if child is element:
                    del parent[index]
                    break
    except (ET.ParseError, DefusedXmlException, LookupError, ValueError):
        # An unknown or multi-byte encoding in the XML declaration raises
        # LookupError or ValueError; neither file is a delivery we read.
        pass
    return None


# Die Lieferung wird durch die DocumentID im InstanceDocument identifiziert.
# Danach folgt pro Block eine weitere DocumentID ("<id>@1", "@2", ...), im
# Beispiel neun Stück, drei davon noch in den ersten 4096 Zeichen. Ein Griff
# nach der ersten DocumentID im Text trifft heute zufällig richtig, darum wird
# hier erst das InstanceDocument eingegrenzt und dann darin gesucht.
#
# Bis #1058 suchten zwei Muster: erst das InstanceDocument,
#   <(?!/)[^>]*\bInstanceDocument\b[^>]*>(.*?)</[^>]*\bInstanceDocument\b[^>]*>
# dann darin die erste DocumentID,
#   <[^>]*\bDocumentID\b[^>]*>([^<]+)</[^>]*\bDocumentID\b[^>]*>
# Ein Kopf voller "<" kostete damit quadratische Zeit. Die Funktionen unten
# liefern für jede Eingabe dasselbe wie diese Muster, laufen aber linear: Ein
# "[^>]*" endet immer am nächsten ">", darum wird der Text an jedem ">"
# geteilt, und pro Abschnitt zählt nur das früheste passende "<", denn dessen
# Rest enthält den aller späteren. Ein "<" im Tag oder in einem Kommentar
# bleibt so wirksam wie im alten Muster; der Importeur übersprang sonst eine
# Datei unter einer ID, die das alte Muster nie gelesen hätte.
_INSTANCE_DOCUMENT_NAME_RE = re.compile(r"\bInstanceDocument\b")
_DOCUMENT_ID_NAME_RE = re.compile(r"\bDocumentID\b")


def _find_tag(text, start, prefix, name_re, *, skip_closing=False):
    """Find the first ``prefix[^>]*name[^>]*>`` at or after ``start``.

    With ``skip_closing`` a tag may not start with "</", as "<(?!/)" did.
    Returns the index of the tag's first character and of its ">", or
    ``(-1, -1)``.
    """
    while True:
        end = text.find(">", start)
        if end == -1:
            return -1, -1
        tag = text.find(prefix, start, end)
        while skip_closing and tag != -1 and text[tag + 1] == "/":
            tag = text.find(prefix, tag + 1, end)
        if tag != -1 and name_re.search(text, tag + len(prefix), end):
            return tag, end
        start = end + 1


def extract_document_id(xml_content):
    """Die DocumentID der Lieferung aus dem Kopf lesen, ohne zu parsen.

    Nimmt auch einen abgeschnittenen Anfang der Datei. Gibt ``None`` zurück,
    wenn die ID nicht sicher bestimmbar ist; der Aufrufer muss dann die volle
    Arbeit machen und darf die Datei nicht überspringen.

    Gilt nur die erste DocumentID innerhalb des ersten InstanceDocument, und
    nur, wenn das InstanceDocument im Kopf auch schliesst.
    """
    if not xml_content:
        return None
    _, opened = _find_tag(
        xml_content, 0, "<", _INSTANCE_DOCUMENT_NAME_RE, skip_closing=True
    )
    if opened == -1:
        return None
    closed, _ = _find_tag(xml_content, opened + 1, "</", _INSTANCE_DOCUMENT_NAME_RE)
    if closed == -1:
        return None
    instance = xml_content[opened + 1 : closed]

    start = 0
    while True:
        _, opened = _find_tag(instance, start, "<", _DOCUMENT_ID_NAME_RE)
        if opened == -1:
            return None
        # "([^<]+)" runs to the next "<", which has to open the closing tag.
        closing = instance.find("<", opened + 1)
        if closing == -1:
            return None
        if closing > opened + 1 and instance.startswith("</", closing):
            end = instance.find(">", closing + 2)
            if end != -1 and _DOCUMENT_ID_NAME_RE.search(instance, closing + 2, end):
                return instance[opened + 1 : closing].strip() or None
        start = opened + 1


def _resolution_minutes(block, required=None):
    resolution = _child(block, "Resolution")
    raw = _text(resolution, "Resolution")
    unit = _text(resolution, "Unit") or "MIN"
    if raw is None:
        return None
    factor = _RESOLUTION_UNIT_MINUTES.get(unit.upper())
    if factor is None:
        return None
    minutes = int(raw) * factor
    if minutes <= 0:
        # A negative resolution would run the timestamps backwards.
        raise ValueError("non-positive E66 resolution")
    if required is not None and minutes != required:
        raise ValueError("E66 resolution outside its profile")
    return minutes


def _block_identity(block):
    consumption = _child(block, "ConsumptionMeteringPoint")
    if consumption is not None:
        return DIRECTION_CONSUMPTION, _text(consumption, "VSENationalID")
    production = _child(block, "ProductionMeteringPoint")
    if production is not None:
        return DIRECTION_PRODUCTION, _text(production, "VSENationalID")
    return None, None


def _channel(block):
    product_id = _path(block, "Product", "ID")
    if product_id is None:
        return None
    code = _text(product_id, "ebIXCode") or _text(product_id, "VSENationalCode")
    return CHANNEL_BY_PRODUCT_CODE.get(code)


class _DuplicateSequence(ValueError):
    """Gleiche Sequenz zweimal innerhalb eines Kanals."""

    def __init__(self, sequence):
        self.sequence = sequence
        super().__init__(sequence)


def _observations(block):
    """Beobachtungen als {sequence: (volume, condition)}.

    Wirft :class:`_DuplicateSequence`, sobald eine Sequenz im selben Block
    doppelt vorkommt. Doppelte Sequenzen sind defekte Daten: die letzte
    Beobachtung still gewinnen zu lassen würde eine der beiden Messungen
    verwerfen, ohne dass jemand davon erfährt.
    """
    values = {}
    for observation in block:
        if _local_name(observation.tag) != "Observation":
            continue
        sequence = _text(observation, "Position", "Sequence")
        volume = _text(observation, "Volume")
        if sequence is None or volume is None:
            continue
        sequence = int(sequence)
        if sequence in values:
            raise _DuplicateSequence(sequence)
        volume = Decimal(volume)
        if not volume.is_finite():
            raise ValueError("non-finite E66 volume")
        values[sequence] = (volume, _text(observation, "Condition"))
    return values


def exact_e66_kwh(value):
    """Validate the 0.001 kWh grid without ambient Decimal rounding.

    The NUMERIC(12,4) reading columns permit eight integer digits. Bound
    magnitude before building a Fraction, including scientific notation.
    """
    number = Decimal(str(value))
    if not number.is_finite() or number < 0:
        raise ValueError("invalid_e66_precision")
    if number >= Decimal(100000000):
        raise ValueError("e66_value_out_of_range")
    if number.is_zero():
        return Fraction(0)
    sign, digits, exponent = number.as_tuple()
    last = len(digits)
    while last and digits[last - 1] == 0:
        last -= 1
    exponent += len(digits) - last
    if exponent < -3:
        raise ValueError("invalid_e66_precision")
    return Fraction(Decimal((sign, digits[:last], exponent)))


def _unique_paths(element, paths):
    """The evidence profile cannot choose between repeated identity fields."""
    for path in paths:
        node = element
        for name in path:
            children = [child for child in node if _local_name(child.tag) == name]
            if len(children) != 1:
                return False
            node = children[0]
    return True


def parse_e66_xml(xml_content, *, include_evidence_metadata=False):
    """E66 Dokument einlesen.

    Returns:
        (document, errors). `document` ist bei einem harten Fehler leer.
        Weiche Probleme stehen in `document["warnings"]`.
    """
    if not xml_content or not xml_content.strip():
        return {}, ["SDAT E66: Leere Datei."]

    if len(xml_content.encode("utf-8")) > MAX_E66_BYTES:
        limit_mb = MAX_E66_BYTES // (1024 * 1024)
        return {}, [f"SDAT E66: Datei zu gross (max. {limit_mb} MB)."]

    try:
        # E66 is defined by an XML schema; a DTD in a delivery is refused.
        root = _safe_xml_fromstring(xml_content, forbid_dtd=True)
    except _PARSE_ERRORS:
        return {}, ["SDAT E66: Ungültiges Dateiformat."]

    try:
        return _parse_document(
            root, include_evidence_metadata=include_evidence_metadata
        )
    # InvalidOperation and Overflow come from Decimal (malformed or huge
    # volumes), OverflowError from out-of-range dates and sequences.
    # ZeroDivisionError came from a resolution of 0, which _resolution_minutes
    # now refuses first; it stays as a backstop. Other arithmetic errors are
    # not caught, so a new defect still surfaces.
    except _PARSE_ERRORS + (
        InvalidOperation,
        decimal.Overflow,
        OverflowError,
        ZeroDivisionError,
    ):
        logger.warning("[SDAT] E66 konnte nicht gelesen werden")
        return {}, ["SDAT E66: Ungültiges Dateiformat."]


def _parse_document(root, *, include_evidence_metadata=False):
    headers = [
        child for child in root if _local_name(child.tag).endswith("HeaderInformation")
    ]
    header = headers[0] if headers else None

    def party_eic(role):
        path = (role, "ID", "EICID")
        if len(headers) != 1 or not _unique_paths(header, (path,)):
            return None
        identifier = _path(header, *path)
        # VSE SDAT-CH 2025 examples and ValidatedMeteredData_CoreComponents_1p6.xsd
        # put the fixed schemeAgencyID on Sender/Receiver > ID > EICID.
        if len(identifier) or identifier.attrib != {"schemeAgencyID": "305"}:
            return None
        return _text(identifier)

    doc_type = _text(header, "InstanceDocument", "DocumentType", "ebIXCode")
    if doc_type != "E66":
        return {}, ["SDAT E66: Keine Messpunkt-Daten gefunden."]

    period = _path(header, "BusinessScopeProcess", "ReportPeriod")
    document = {
        "document_id": _text(header, "InstanceDocument", "DocumentID"),
        "doc_type": doc_type,
        "sender_id": party_eic("Sender"),
        "receiver_id": party_eic("Receiver"),
        "document_created_at": _utc(_text(header, "InstanceDocument", "Creation")),
        "period_start": _utc(_text(period, "StartDateTime")),
        "period_end": _utc(_text(period, "EndDateTime")),
        "vnb_community_id": None,
        "block_count": 0,
        "point_ids": [],
        "declared_point_ids": set(),
        "rows": [],
        "warnings": [],
        "veracity_flags": [],
    }
    if include_evidence_metadata:
        document["evidence_metadata"] = {
            "unambiguous_header": len(headers) == 1
            and _unique_paths(
                header,
                (
                    ("InstanceDocument", "DocumentID"),
                    ("InstanceDocument", "DocumentType", "ebIXCode"),
                    ("InstanceDocument", "Status"),
                    ("InstanceDocument", "Creation"),
                    ("BusinessScopeProcess", "ReportPeriod", "StartDateTime"),
                    ("BusinessScopeProcess", "ReportPeriod", "EndDateTime"),
                ),
            ),
            "document_status": _text(header, "InstanceDocument", "Status"),
            "created_at": _text(header, "InstanceDocument", "Creation"),
            "period_start": _text(period, "StartDateTime"),
            "period_end": _text(period, "EndDateTime"),
            "blocks": [],
        }

    reason_code = _text(
        header, "BusinessScopeProcess", "BusinessReasonType", "VSENationalCode"
    )
    groups, warnings, hard_error = _collect_groups(
        root, document, _PROFILE_RESOLUTION_MINUTES.get(reason_code)
    )
    if hard_error:
        return {}, [hard_error]
    if not groups:
        return {}, ["SDAT E66: Keine Messpunkt-Daten gefunden."]

    document["warnings"] = warnings
    document["point_ids"] = sorted({point for point, _ in groups})
    document["declared_point_ids"] = sorted(document["declared_point_ids"])
    document["rows"] = _build_rows(groups, warnings)
    _warn_on_balance(document["rows"], warnings)
    _warn_on_interval_count(document, groups, warnings)
    _flag_series_anomalies(document, document["rows"])
    return document, []


def _collect_groups(root, document, required_resolution=None):
    """Blöcke nach (Messpunkt, Richtung) gruppieren."""
    groups = {}
    warnings = []
    unit_error = None

    for block in root:
        if _local_name(block.tag) != "MeteringData":
            continue
        document["block_count"] += 1

        direction, point_id = _block_identity(block)
        # Checked before any skip, so a skipped block cannot hide a resolution
        # the document must refuse (#1057).
        resolution = _resolution_minutes(block, required_resolution)
        for element in block:
            if _local_name(element.tag) in (
                "ConsumptionMeteringPoint",
                "ProductionMeteringPoint",
            ):
                for identity in element:
                    if _local_name(identity.tag) == "VSENationalID" and (
                        declared := (identity.text or "").strip()
                    ):
                        document["declared_point_ids"].add(declared)
        if "evidence_metadata" in document:
            product = _path(block, "Product", "ID")
            document["evidence_metadata"]["blocks"].append(
                {
                    "metering_point_id": point_id,
                    "unambiguous_block": sum(
                        _local_name(child.tag)
                        in {"ConsumptionMeteringPoint", "ProductionMeteringPoint"}
                        for child in block
                    )
                    == 1
                    and _unique_paths(
                        block,
                        (
                            ("Community", "CommunityID"),
                            (
                                "ConsumptionMeteringPoint"
                                if direction == DIRECTION_CONSUMPTION
                                else "ProductionMeteringPoint",
                                "VSENationalID",
                            ),
                            ("Product", "ID"),
                            ("Product", "MeasureUnit"),
                            ("Interval", "StartDateTime"),
                            ("Interval", "EndDateTime"),
                            ("Resolution", "Resolution"),
                            ("Resolution", "Unit"),
                        ),
                    )
                    and product is not None
                    and sum(
                        _local_name(child.tag) in {"ebIXCode", "VSENationalCode"}
                        for child in product
                    )
                    == 1,
                    "direction": direction,
                    "community_id": _text(block, "Community", "CommunityID"),
                    "unit": _text(block, "Product", "MeasureUnit"),
                    "product_code": _text(product, "ebIXCode")
                    or _text(product, "VSENationalCode"),
                    "channel": _channel(block),
                    "start": _text(block, "Interval", "StartDateTime"),
                    "end": _text(block, "Interval", "EndDateTime"),
                    "resolution": resolution,
                    "observations": [
                        {
                            "sequence": _text(obs, "Position", "Sequence"),
                            "value": _text(obs, "Volume"),
                            "condition": _text(obs, "Condition"),
                            "unambiguous": _unique_paths(
                                obs, (("Position", "Sequence"), ("Volume",))
                            )
                            and sum(
                                _local_name(child.tag) == "Condition" for child in obs
                            )
                            <= 1,
                        }
                        for obs in block
                        if _local_name(obs.tag) == "Observation"
                    ],
                }
            )
        if not point_id:
            warnings.append("Block ohne Messpunkt übersprungen.")
            continue

        unit = _text(block, "Product", "MeasureUnit")
        if unit and unit.upper() != "KWH":
            # Ein Feed in Wh würde jede Abrechnung um Faktor 1000 verfälschen.
            unit_error = f"SDAT E66: Unerwartete Masseinheit {unit}."
            break

        channel = _channel(block)
        if channel is None:
            warnings.append(
                f"Messpunkt {mask_point_id(point_id)}: unbekannter Produktcode "
                "übersprungen."
            )
            continue

        interval_start = _utc(_text(block, "Interval", "StartDateTime"))
        if resolution is None or interval_start is None:
            warnings.append(
                f"Messpunkt {mask_point_id(point_id)}: Intervall oder Auflösung "
                "fehlt, Block übersprungen."
            )
            continue

        community = _text(block, "Community", "CommunityID")
        if community and not document["vnb_community_id"]:
            document["vnb_community_id"] = community

        key = (point_id, direction)
        existing = groups.get(key)
        if existing and (
            existing["start"] != interval_start or existing["resolution"] != resolution
        ):
            return (
                groups,
                warnings,
                f"SDAT E66: Messpunkt {mask_point_id(point_id)} hat widersprüchliche Intervalle.",
            )

        group = groups.setdefault(
            key,
            {"start": interval_start, "resolution": resolution, "channels": {}},
        )
        try:
            channel_observations = _observations(block)
        except _DuplicateSequence as duplicate:
            detail = (
                f"SDAT E66: Messpunkt {mask_point_id(point_id)} ({direction}), "
                f"Kanal {channel}: doppelte Sequenz {duplicate.sequence}."
            )
            return groups, warnings, detail
        previous = group["channels"].get(channel)
        if previous is not None:
            # Zwei Blöcke beanspruchen dasselbe Fenster. Die Daten bleiben
            # wie bisher (letzter Block gewinnt), aber ein Widerspruch wird
            # sichtbar statt still verworfen (#517). Identische Wiederholung
            # ist eine harmlose erneute Lieferung und bleibt unbeflaggt.
            conflicts = sorted(
                sequence
                for sequence, value in channel_observations.items()
                if sequence in previous and previous[sequence][0] != value[0]
            )
            if conflicts:
                document.setdefault("veracity_flags", []).append(
                    {
                        "kind": "duplicate_window",
                        "metering_point_id": point_id,
                        "direction": direction,
                        "window_start": interval_start,
                        "window_end": None,
                        "detail": (
                            f"Kanal {channel}: zweiter Block widerspricht in "
                            f"{len(conflicts)} Sequenzen."
                        ),
                    }
                )
        group["channels"][channel] = channel_observations

    return groups, warnings, unit_error


def _build_rows(groups, warnings):
    rows = []
    for (point_id, direction), group in sorted(groups.items()):
        channels = group["channels"]
        for name in ("total", "grid", "community"):
            if name not in channels:
                warnings.append(
                    f"Messpunkt {mask_point_id(point_id)} ({direction}): "
                    f"Kanal {name} fehlt."
                )

        sequences = sorted({seq for values in channels.values() for seq in values})
        for sequence in sequences:
            measured_at = group["start"] + timedelta(
                minutes=(sequence - 1) * group["resolution"]
            )
            volumes = {}
            condition = None
            for name in ("total", "grid", "community"):
                entry = channels.get(name, {}).get(sequence)
                volumes[name] = entry[0] if entry else None
                if condition is None and entry and entry[1]:
                    condition = entry[1]

            rows.append(
                {
                    "metering_point_id": point_id,
                    "direction": direction,
                    "measured_at": measured_at,
                    "resolution_minutes": group["resolution"],
                    "total_kwh": volumes["total"],
                    "grid_kwh": volumes["grid"],
                    "community_kwh": volumes["community"],
                    "condition_code": condition,
                }
            )
    return rows


def _warn_on_balance(rows, warnings):
    """Prüfen, ob total dem Anteil aus Netz und LEG entspricht."""
    deviations = []
    for row in rows:
        total, grid, community = (
            row["total_kwh"],
            row["grid_kwh"],
            row["community_kwh"],
        )
        if total is None or grid is None or community is None:
            continue
        deviation = abs(total - (grid + community))
        if deviation > E66_BALANCE_TOLERANCE_KWH:
            deviations.append((deviation, row))

    if not deviations:
        return

    worst = max(deviation for deviation, _ in deviations)
    examples = ", ".join(
        f"{mask_point_id(row['metering_point_id'])} {row['direction']} "
        f"{row['measured_at']:%Y-%m-%d %H:%MZ}"
        for _, row in deviations[:3]
    )
    warnings.append(
        f"{len(deviations)} Intervalle mit Kanalsumme-Abweichung "
        f"(max. {worst} kWh): {examples}"
    )


def _flag_series_anomalies(document, rows):
    """Flatline und Grössenordnungs-Sprünge als Veracity-Flags vermerken.

    Heuristisch und konservativ: ein Flag verwirft nichts und korrigiert
    nichts, es macht ein unplausibel aussehendes Fenster nur sichtbar (#517).
    """
    series = {}
    for row in rows:
        series.setdefault((row["metering_point_id"], row["direction"]), []).append(row)

    for (point_id, direction), series_rows in sorted(series.items()):
        _flag_flatline(document, point_id, direction, series_rows)
        _flag_magnitude_jumps(document, point_id, direction, series_rows)


def _flag_flatline(document, point_id, direction, series_rows):
    """Identische ungleich-Null Werte über die Schwellenzahl Intervalle."""
    run_value, run_start, run_length = None, 0, 0
    for index, row in enumerate(series_rows):
        value = row["total_kwh"]
        if value is not None and value == run_value and value != 0:
            run_length += 1
        else:
            run_value, run_start, run_length = value, index, 1
        if (
            run_value is not None
            and run_value != 0
            and run_length == E66_FLATLINE_INTERVALS
        ):
            document.setdefault("veracity_flags", []).append(
                {
                    "kind": "flatline",
                    "metering_point_id": point_id,
                    "direction": direction,
                    "window_start": series_rows[run_start]["measured_at"],
                    "window_end": row["measured_at"],
                    "detail": (
                        f"{run_length} Intervalle mit identischem Wert {run_value} kWh."
                    ),
                }
            )


def _flag_magnitude_jumps(document, point_id, direction, series_rows):
    """Ein Vielfaches des Reihenmedians, aber mindestens die Absolutschwelle."""
    nonzero = sorted(
        row["total_kwh"]
        for row in series_rows
        if row["total_kwh"] is not None and row["total_kwh"] != 0
    )
    if not nonzero:
        return
    median = nonzero[len(nonzero) // 2]
    threshold = max(E66_MAGNITUDE_JUMP_MIN_KWH, E66_MAGNITUDE_JUMP_FACTOR * median)
    for row in series_rows:
        value = row["total_kwh"]
        if value is not None and value > threshold:
            document.setdefault("veracity_flags", []).append(
                {
                    "kind": "magnitude_jump",
                    "metering_point_id": point_id,
                    "direction": direction,
                    "window_start": row["measured_at"],
                    "window_end": None,
                    "detail": f"{value} kWh gegen Median {median} kWh der Reihe.",
                }
            )


def _warn_on_interval_count(document, groups, warnings):
    """Erwartete Intervallzahl aus dem Berichtszeitraum ableiten.

    Nicht fest 480 annehmen: der Zeitraum ist an lokale Mitternacht verankert,
    ein Fenster über den Zeitumstellungssonntag hat 476 oder 484 Intervalle.
    """
    start, end = document["period_start"], document["period_end"]
    if not start or not end:
        return
    for (point_id, direction), group in groups.items():
        minutes = (end - start).total_seconds() / 60
        expected = int(minutes // group["resolution"])
        actual = len({seq for values in group["channels"].values() for seq in values})
        if expected and actual != expected:
            warnings.append(
                f"Messpunkt {mask_point_id(point_id)} ({direction}): "
                f"{actual} Intervalle statt {expected}."
            )


def parse_e66_file(path):
    """E66 Datei von der Platte lesen und einlesen."""
    try:
        with open(path, encoding="utf-8") as handle:
            return parse_e66_xml(handle.read())
    except OSError:
        return {}, [f"SDAT E66: Datei nicht lesbar: {path}"]
